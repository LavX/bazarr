# coding=utf-8
"""The container must not hand the application tree to the runtime user.

The entrypoint used to ``chown /app/bazarr`` to PUID:PGID before dropping
privileges, so every process running as that user, including each Provider Hub
worker, could rewrite the ``.py`` files the host imports on the next restart.
That is what made the worker subprocess a fault boundary and not a security
boundary. The tree is root-owned now, and the one runtime writer under it, the
binaries downloader, writes under the configuration directory instead.

These assertions are about files nobody imports (the entrypoint, the reference
compose, the install guide), which is exactly why they rot silently: a later
edit that reintroduces the chown, or drops ``read_only`` from the compose users
copy, breaks nothing that any other test runs.
"""

import hashlib
import logging
import os
import re
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace

import pytest
import yaml

ROOT = os.path.realpath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _entrypoint():
    with open(os.path.join(ROOT, "docker", "entrypoint.sh")) as handle:
        return handle.read()


def _compose():
    with open(os.path.join(ROOT, "docker-compose.yml")) as handle:
        return yaml.safe_load(handle)


def _readme_compose():
    """The compose block under README's "Docker Compose Setup" heading.

    The single most copied configuration in the repository, and for a while the
    only one still shipping without any of this.
    """
    with open(os.path.join(ROOT, "README.md")) as handle:
        readme = handle.read()
    block = re.search(r"### Docker Compose Setup.*?```yaml\n(.*?)```", readme, re.S)
    assert block, "the README no longer has a Docker Compose Setup block to check"
    return yaml.safe_load(block.group(1))


def _installer_compose():
    """Run install.sh's generator and parse what it writes.

    The one-liner installer writes the compose file most new installs actually
    run, so asserting on the reference file alone would leave it unguarded. The
    function is extracted rather than sourced because install.sh ends in
    `main "$@"`, and sourcing it whole would run the installer.
    """
    with open(os.path.join(ROOT, "site", "install.sh")) as handle:
        script = handle.read()
    body = re.search(r"^generate_compose\(\) \{.*?^\}", script, re.S | re.M)
    assert body, (
        "generate_compose() is gone from install.sh, or no longer starts at column 0"
    )

    # bazarr_port, movies, tv, flaresolverr
    program = body.group(0) + "\ngenerate_compose 6767 /srv/movies /srv/tv y\n"
    result = subprocess.run(
        ["bash", "-c", program], capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, f"generate_compose failed: {result.stderr}"
    return yaml.safe_load(result.stdout)


def _guide():
    with open(os.path.join(ROOT, "site", "guides", "getting-started.html")) as handle:
        return handle.read()


def _dockerfile():
    with open(os.path.join(ROOT, "Dockerfile")) as handle:
        return handle.read()


def _assert_hardened(service, where):
    assert service.get("read_only") is True, f"read_only: true is missing from {where}"

    tmpfs = service.get("tmpfs", [])
    mounted = [entry.split(":", 1)[0] for entry in tmpfs]
    assert "/tmp" in mounted, (
        f"{where} has read_only without a tmpfs for /tmp, which breaks subtitle bundle "
        f"downloads and every worker temporary directory: {tmpfs}"
    )
    assert any(entry.startswith("/tmp:") and "size=" in entry for entry in tmpfs), (
        f"the /tmp tmpfs in {where} has no size= cap, so it may grow to half of host RAM "
        f"and is charged to the host rather than the container: {tmpfs}"
    )

    assert service.get("cap_drop") == ["ALL"], (
        f"cap_drop: [ALL] is missing from {where}"
    )
    assert service.get("cap_add") == ["CHOWN", "SETUID", "SETGID"], (
        f"{where} adds back a different capability set than the startup needs: "
        f"{service.get('cap_add')}"
    )
    assert "no-new-privileges:true" in service.get("security_opt", []), (
        f"no-new-privileges:true is missing from {where}"
    )


def test_the_entrypoint_never_gives_the_application_tree_to_the_runtime_user():
    offenders = [
        line.strip()
        for line in _entrypoint().splitlines()
        if "chown" in line and "/app" in line
    ]
    assert not offenders, (
        "The entrypoint still chowns the application tree, so anything running as "
        f"PUID can rewrite the code the host imports: {offenders}"
    )


def test_the_entrypoint_drops_privileges_by_number():
    """usermod writes /etc/passwd, which ``read_only: true`` makes read-only.

    Dropping to the numeric uid:gid works either way; relying on usermod having
    succeeded would silently leave the process running as uid 1000 on a hardened
    host.
    """
    assert 'setpriv --reuid "$PUID" --regid "$PGID"' in _entrypoint(), (
        "The entrypoint must use the numeric uid and gid, not a user name whose "
        "uid was only remapped if /etc was writable."
    )


@pytest.mark.skipif(
    os.geteuid() != 0, reason="requires root to exercise the real privilege drop"
)
@pytest.mark.parametrize(
    "startup_gid,supplementary,allowed",
    [
        (0, [0, 23456], True),
        (0, [0], False),
        (23457, [0, 23456, 23457], True),
    ],
)
def test_privilege_drop_preserves_only_supplied_nonroot_groups(
    startup_gid, supplementary, allowed
):
    """Exercise the real kernel credentials against a disposable local socket."""
    with tempfile.TemporaryDirectory(
        prefix="bazarr-group-test-", dir="/tmp"
    ) as directory:
        os.chmod(directory, 0o755)
        path = os.path.join(directory, "fixture.sock")
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(path)
            os.chown(path, 0, 23456)
            os.chmod(path, 0o660)
            listener.listen(1)
            text = _entrypoint()
            drop = text[text.index("startup_gid=$(id -g)") :]
            drop = drop.replace('/usr/bin/tini -s -- env HOME=/config "$@"', '"$@"')
            client = (
                "import os,socket,sys; "
                "print(os.getuid(), os.getgid(), os.getgroups(), flush=True); "
                "s=socket.socket(socket.AF_UNIX); s.connect(sys.argv[1])"
            )

            def set_groups():
                os.setgroups(supplementary)
                os.setgid(startup_gid)

            result = subprocess.run(
                ["bash", "-c", drop, "drop-test", sys.executable, "-c", client, path],
                env={**os.environ, "PUID": "12345", "PGID": "12346"},
                preexec_fn=set_groups,
                text=True,
                capture_output=True,
                timeout=10,
            )
            assert (
                result.stdout.splitlines()[-1]
                == f"12345 12346 {([23456] if allowed else [])}"
            )
            assert (result.returncode == 0) is allowed, result.stderr
            if not allowed:
                assert "PermissionError" in result.stderr


def test_the_entrypoint_has_a_non_root_branch_that_never_changes_identity():
    """A container started with ``user:`` cannot change groups or identity.

    The drop needs setgroups and setgid, which only root has, so it fails with
    "operation not permitted" even when the ids already match. The branch has to
    sit before every root-only step and exec the app directly.
    """
    text = _entrypoint()
    branch = re.search(
        r'^if \[\[ "\$\(id -u\)" != "0" \]\]; then\n(.*?)^fi$', text, re.S | re.M
    )
    assert branch, "the entrypoint has no early branch for a non-root start"

    body = branch.group(1)
    assert "setpriv" not in body, "the non-root branch must not change identity"
    assert 'exec /usr/bin/tini -s -- env HOME=/config "$@"' in body, (
        "the non-root branch must exec the app without changing identity"
    )

    for step in ("usermod -o", "groupmod -o", 'chown "$PUID:$PGID"', "exec setpriv"):
        later = text.find(step, branch.end())
        assert later != -1, f"{step} should still run on the root path"

    assert "exit 1" in body, (
        "an unusable /config must stop the start, not warn and go on"
    )


def _non_root_branch():
    text = _entrypoint()
    branch = re.search(
        r'^if \[\[ "\$\(id -u\)" != "0" \]\]; then\n(.*?)^fi$', text, re.S | re.M
    )
    assert branch
    return branch.group(1)


def _run_non_root_branch(tmp_path, config):
    """Run the branch with /config pointed at ``config`` and tini replaced by a stub."""
    stub = tmp_path / "tini"
    stub.write_text('#!/bin/sh\necho "TINI $*"\n')
    stub.chmod(0o755)
    body = (
        _non_root_branch()
        .replace("/usr/bin/tini", str(stub))
        .replace("/config", str(config))
    )
    program = f'id() {{ [ "$1" = -u ] && echo 5000 || echo 5000; }}\n{body}'
    return subprocess.run(
        ["bash", "-c", program, "entry", "python", "app.py"],
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_the_non_root_branch_runs_the_app_when_config_is_writable(tmp_path):
    result = _run_non_root_branch(tmp_path, tmp_path)
    assert result.returncode == 0, result.stderr
    assert "TINI -s -- env HOME=" in result.stdout and "python app.py" in result.stdout
    assert not list(tmp_path.glob(".write-probe.*")), "the write probe was left behind"


def test_the_non_root_branch_names_a_missing_config(tmp_path):
    result = _run_non_root_branch(tmp_path, tmp_path / "nope")
    assert result.returncode == 1
    assert "missing" in result.stderr and "TINI" not in result.stdout


@pytest.mark.skipif(
    os.geteuid() == 0, reason="root writes anywhere, so there is nothing to refuse"
)
def test_the_non_root_branch_refuses_an_unwritable_config(tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o555)
    try:
        result = _run_non_root_branch(tmp_path, locked)
    finally:
        locked.chmod(0o755)
    assert result.returncode == 1
    assert "not writable" in result.stderr and "TINI" not in result.stdout


@pytest.mark.skipif(
    os.geteuid() == 0, reason="root writes anywhere, so there is nothing to refuse"
)
def test_the_non_root_branch_refuses_a_stale_subdirectory(tmp_path):
    (tmp_path / "db").mkdir()
    (tmp_path / "db").chmod(0o555)
    try:
        result = _run_non_root_branch(tmp_path, tmp_path)
    finally:
        (tmp_path / "db").chmod(0o755)
    assert result.returncode == 1
    assert f"{tmp_path}/db is not writable" in result.stderr


def _dockerfile_instruction(name):
    """The last ``name`` instruction of the Dockerfile, with its JSON argument list."""
    import json

    matches = re.findall(rf"^{name} (\[.*\])\s*$", _dockerfile(), re.M)
    assert matches, f"the Dockerfile has no exec-form {name} instruction"
    return json.loads(matches[-1])


def test_the_entrypoint_makes_tini_pid_1_after_the_privilege_drop():
    """Orphaned plugin worker processes need an init to reap them.

    tini has to sit on the unprivileged side of the drop: a root tini cannot
    signal a PUID process once CAP_KILL is dropped, which the hardened compose
    files do, so `docker stop` would end in SIGKILL.
    """
    assert _dockerfile_instruction("ENTRYPOINT") == ["/entrypoint.sh"]

    last = _entrypoint().rstrip().splitlines()[-1]
    assert (
        last
        == 'exec setpriv --reuid "$PUID" --regid "$PGID" "${group_option[@]}" /usr/bin/tini -s -- env HOME=/config "$@"'
    ), (
        f"the entrypoint no longer ends by exec-ing tini under the PUID:PGID drop: {last}"
    )


def test_the_command_chain_under_tini_is_unchanged():
    assert _dockerfile_instruction("CMD") == [
        "python",
        "docker/supervisor.py",
        "--no-update",
        "--config",
        "/config",
    ]

    assert _dockerfile_instruction("ENTRYPOINT") == ["/entrypoint.sh"]
    assert not re.search(r"^USER ", _dockerfile(), re.M)


def test_tini_is_installed_from_a_pinned_package_and_checked_at_build_time():
    dockerfile = _dockerfile()
    assert re.search(r"^ARG TINI_VERSION=\d+\.\d+\.\d+-\d+$", dockerfile, re.M), (
        "the tini package version is no longer pinned"
    )
    assert '"tini=${tini_candidate}"' in dockerfile, (
        "the tini install no longer uses the checked candidate"
    )
    assert '"^${tini_re}(\\+b[0-9]+)?\\$"' in dockerfile, (
        "the tini candidate is no longer matched exactly against TINI_VERSION plus an optional +bN"
    )
    assert "tini=${TINI_VERSION}*" not in dockerfile, (
        "the tini pin is a prefix glob again (0.19.0-3 matches 0.19.0-30)"
    )
    assert "test -x /usr/bin/tini" in dockerfile, (
        "the build no longer checks that tini is where the entrypoint expects it"
    )


def test_the_reference_compose_does_not_need_kill_for_tini():
    """Signals reach tini from the daemon and tini runs as the app user, so no
    extra capability may be added back for it."""
    assert _compose()["services"]["bazarr"].get("cap_add") == [
        "CHOWN",
        "SETUID",
        "SETGID",
    ]


def test_the_reference_compose_hardens_the_bazarr_service():
    _assert_hardened(
        _compose()["services"]["bazarr"], "the reference docker-compose.yml"
    )


def test_the_readme_compose_hardens_the_bazarr_service():
    _assert_hardened(
        _readme_compose()["services"]["bazarr"], "the README's compose block"
    )


def test_the_installer_writes_a_hardened_compose():
    _assert_hardened(
        _installer_compose()["services"]["bazarr"],
        "the compose file install.sh generates",
    )


def test_only_the_three_capabilities_the_startup_needs_are_added_back():
    """Nothing boots under a bare ``cap_drop: [ALL]``.

    The entrypoint starts as root: it needs CHOWN to hand /config to PUID:PGID
    and SETUID/SETGID to become that user, and the privilege drop fails without the
    last two, which would leave the container dead rather than insecure. Every
    other default capability is gone, and the dropped-privilege process that
    runs Bazarr and the Provider Hub workers holds none at all.

    _assert_hardened already pins the set everywhere; this says why it is that
    set, so a later reader does not "tidy" it back to a bare cap_drop.
    """
    assert _compose()["services"]["bazarr"].get("cap_add") == [
        "CHOWN",
        "SETUID",
        "SETGID",
    ]


def test_the_image_refuses_to_build_an_application_tree_it_does_not_own():
    """The Dockerfile assertion is the only thing standing between a stray
    COPY --chown and a writable /app, and nothing else would notice."""
    dockerfile = _dockerfile()
    assert (
        "find /app" in dockerfile
        and "! -user root" in dockerfile
        and "-perm /go=w" in dockerfile
    ), (
        "the Dockerfile no longer asserts that /app is root-owned and not group/other "
        "writable, so the ownership half of this fix has nothing holding it in place"
    )
    assert "/app/bazarr/bin" not in dockerfile, (
        "the image creates the old binaries directory inside the application tree again"
    )


@pytest.mark.parametrize(
    "flag",
    [
        "read_only: true",
        "cap_drop:",
        "no-new-privileges:true",
        "tmpfs:",
        "--read-only",
        "--cap-drop ALL",
        "--cap-add CHOWN --cap-add SETUID --cap-add SETGID",
        "cap_add:",
        "--security-opt no-new-privileges:true",
        "--tmpfs /tmp",
    ],
)
def test_the_install_guide_documents_the_same_hardening(flag):
    assert flag in _guide(), (
        f"The Docker install guide no longer shows {flag!r}, so the configuration users "
        "copy is weaker than the one the image is built for."
    )


def test_downloaded_binaries_land_outside_the_application_tree(monkeypatch):
    from app.get_args import args
    from utilities import binaries

    monkeypatch.setattr(args, "config_dir", "/config")
    resolved = binaries.binaries_dir()

    assert not resolved.startswith(ROOT + os.sep), (
        f"The binaries downloader still writes into the application tree ({resolved}), "
        "which is root-owned and read-only in the image."
    )
    assert resolved.startswith(os.path.realpath("/config") + os.sep)


# --- where the binaries downloader writes -----------------------------------
#
# These drive the real functions against tmp_path. The point is the behaviour,
# not the arithmetic: asserting that legacy_binaries_dir() equals the expression
# inside legacy_binaries_dir() would pass no matter what the downloader does.


@pytest.fixture
def unreachable_args(monkeypatch):
    """Make `from app.get_args import args` raise, the way a worker sees it.

    The sports analysis worker installs an import hook that refuses `app`
    imports outright. A None entry in sys.modules gives the same answer.
    """
    monkeypatch.setitem(sys.modules, "app.get_args", None)


def test_binaries_land_under_the_config_directory(monkeypatch, tmp_path):
    from app.get_args import args
    from utilities import binaries

    monkeypatch.setattr(args, "config_dir", str(tmp_path))
    assert binaries.binaries_dir() == os.path.realpath(tmp_path / "managed" / "bin")


def test_the_config_directory_can_come_from_the_environment(
    monkeypatch, tmp_path, unreachable_args
):
    """A process that cannot import the application still has BAZARR_CONFIG_DIR."""
    from utilities import binaries

    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    assert binaries.binaries_dir() == os.path.realpath(tmp_path / "managed" / "bin")


def test_without_any_config_directory_the_legacy_location_is_used(
    monkeypatch, unreachable_args
):
    """The sports analysis worker: no `app` import, and an environment scrubbed
    down to PATH. Neither source resolves, so the old location is all there is."""
    from utilities import binaries

    monkeypatch.delenv("BAZARR_CONFIG_DIR", raising=False)
    assert binaries.binaries_dir() == binaries.legacy_binaries_dir()


def _stub_binary(monkeypatch, tmp_path, payload):
    """Point the downloader at a fake catalogue entry under tmp_path.

    Returns the list that records download URLs. Nothing here touches the
    network or the real application tree.
    """
    from app.get_args import args
    from utilities import binaries

    monkeypatch.setattr(args, "config_dir", str(tmp_path / "config"))
    monkeypatch.setattr(
        binaries,
        "legacy_binaries_dir",
        lambda: os.path.realpath(tmp_path / "app" / "bin"),
    )
    monkeypatch.setattr(binaries.platform, "system", lambda: "Linux")
    monkeypatch.setattr(binaries.platform, "machine", lambda: "x86_64")
    # Nothing on PATH, so the download path is the one under test.
    monkeypatch.setattr(binaries, "which", lambda name: None)

    monkeypatch.setattr(
        binaries,
        "get_binaries_from_json",
        lambda: [
            {
                "system": "Linux",
                "machine": "x86_64",
                "directory": "ffmpeg",
                "name": "ffmpeg",
                "checksum": hashlib.md5(payload).hexdigest(),
                "url": "https://github.com/LavX/bazarr-binaries/raw/master/bin/Linux/x86_64/ffmpeg/ffmpeg",
            }
        ],
    )

    requested = []

    def fake_get(url, *args_, **kwargs):
        requested.append(url)
        return SimpleNamespace(content=payload)

    monkeypatch.setattr(binaries.requests, "get", fake_get)
    return requested


def test_a_matching_binary_in_the_legacy_location_is_used_instead_of_downloading(
    monkeypatch, tmp_path
):
    """The upgrade case. Re-fetching ffmpeg because it moved would be a
    regression every existing install pays for on its next start."""
    from utilities import binaries

    payload = b"#!/bin/sh\nexit 0\n"
    requested = _stub_binary(monkeypatch, tmp_path, payload)

    legacy_exe = tmp_path / "app" / "bin" / "Linux" / "x86_64" / "ffmpeg" / "ffmpeg"
    legacy_exe.parent.mkdir(parents=True)
    legacy_exe.write_bytes(payload)

    resolved = binaries.get_binary("ffmpeg")

    assert resolved == str(legacy_exe.resolve()), "the existing binary was not reused"
    assert requested == [], f"it downloaded anyway: {requested}"
    assert not (tmp_path / "config" / "managed").exists(), (
        "it wrote to the new location even though the old copy already matched"
    )


def test_a_downloaded_binary_is_only_ever_written_under_the_config_directory(
    monkeypatch, tmp_path
):
    from utilities import binaries

    payload = b"#!/bin/sh\nexit 1\n"
    requested = _stub_binary(monkeypatch, tmp_path, payload)

    resolved = binaries.get_binary("ffmpeg")

    expected = (
        tmp_path
        / "config"
        / "managed"
        / "bin"
        / "Linux"
        / "x86_64"
        / "ffmpeg"
        / "ffmpeg"
    )
    assert resolved == str(expected.resolve())
    assert expected.read_bytes() == payload
    assert requested == [
        "https://github.com/LavX/bazarr-binaries/raw/master/bin/Linux/x86_64/ffmpeg/ffmpeg"
    ]
    assert not (tmp_path / "app" / "bin").exists(), (
        "the downloader created its directory inside the application tree, which is "
        "root-owned and read-only in the image"
    )
    assert os.access(expected, os.X_OK), "the downloaded binary was not made executable"


def test_a_stale_legacy_binary_does_not_win_over_a_fresh_download(
    monkeypatch, tmp_path
):
    """Checksum, not location: a legacy copy that no longer matches is ignored,
    and the download still lands in the new place."""
    from utilities import binaries

    payload = b"#!/bin/sh\nexit 2\n"
    requested = _stub_binary(monkeypatch, tmp_path, payload)

    legacy_exe = tmp_path / "app" / "bin" / "Linux" / "x86_64" / "ffmpeg" / "ffmpeg"
    legacy_exe.parent.mkdir(parents=True)
    legacy_exe.write_bytes(b"an older build\n")

    resolved = binaries.get_binary("ffmpeg")

    assert requested == [
        "https://github.com/LavX/bazarr-binaries/raw/master/bin/Linux/x86_64/ffmpeg/ffmpeg"
    ]
    assert resolved.startswith(str(tmp_path / "config" / "managed" / "bin"))
    assert legacy_exe.read_bytes() == b"an older build\n", "the old tree was written to"


# --- the update installer must not run against a tree it does not own --------
#
# main.py called apply_update() unconditionally, outside the no_update gate. A
# /config carried over from a source install can still hold that install's
# queued release, and /config outlives the install that wrote it.
#
# Measured both ways before writing the gate. Against a tree the process cannot
# write, apply_update() logs "unable to unzip release" with a PermissionError
# and its finally: clause does remove the archive, so that is one noisy boot
# rather than a loop. Against a WRITABLE tree, which is exactly the development
# container the guide documents (source bind-mounted over /app/bazarr,
# read_only dropped), it unpacks the stale release and then update_cleaner
# deletes the files the archive did not contain. That is the one that matters.


@pytest.fixture
def staged_release(monkeypatch, tmp_path):
    """A config directory holding a queued release, and a writable app tree.

    ``check_update.__file__`` is repointed into tmp_path for every test that
    uses this fixture, not just the ones that call the real extractor. That is
    deliberate: apply_update() derives the directory it unpacks over from that
    attribute, so a test which forgets to set it does not fail, it rewrites the
    checkout it is running from. Pinning it here makes that unreachable.
    """
    import zipfile

    from app.check_update import args

    config_dir = tmp_path / "config"
    app_root = tmp_path / "app" / "bazarr"
    (app_root / "bazarr" / "app").mkdir(parents=True)
    (app_root / "bazarr.py").write_text("the installed copy\n")
    (app_root / "keep_me.txt").write_text("not in the archive\n")

    bazarr_zip = config_dir / "update" / "bazarr.zip"
    bazarr_zip.parent.mkdir(parents=True)
    with zipfile.ZipFile(bazarr_zip, "w") as archive:
        # Real release zips record the root directory. Without that entry the
        # extractor's zip_root_directory heuristic picks the first file instead,
        # every member is skipped, and a test written on such a zip proves
        # nothing at all.
        archive.writestr("bazarr-9.9.9/", "")
        archive.writestr("bazarr-9.9.9/bazarr.py", "from the archive\n")

    monkeypatch.setattr(args, "config_dir", str(config_dir))
    monkeypatch.setattr(
        check_update_module(),
        "__file__",
        str(app_root / "bazarr" / "app" / "check_update.py"),
    )
    return SimpleNamespace(config_dir=config_dir, app_root=app_root, zip=bazarr_zip)


def check_update_module():
    from app import check_update

    return check_update


def test_an_externally_managed_install_never_unpacks_a_release(
    monkeypatch, staged_release
):
    from app.check_update import args

    check_update = check_update_module()
    monkeypatch.setattr(args, "no_update", True)
    called = []
    monkeypatch.setattr(check_update, "apply_update", lambda: called.append(True))

    check_update.install_downloaded_update()

    assert called == [], (
        "apply_update ran on an install that is updated from the outside"
    )


def test_the_stale_archive_is_discarded_rather_than_left_to_be_retried(
    staged_release, monkeypatch, caplog
):
    from app.check_update import args

    check_update = check_update_module()
    monkeypatch.setattr(args, "no_update", True)

    with caplog.at_level(logging.INFO):
        check_update.install_downloaded_update()

    assert not staged_release.zip.exists(), (
        "the archive survived, so the next boot has the same decision to make again"
    )
    assert any(
        "discarded a leftover release archive" in record.message
        for record in caplog.records
    ), f"nothing said why the archive went away: {[r.message for r in caplog.records]}"


def test_discarding_says_nothing_when_there_is_no_archive(
    monkeypatch, tmp_path, caplog
):
    from app.check_update import args

    check_update = check_update_module()
    monkeypatch.setattr(args, "config_dir", str(tmp_path))
    monkeypatch.setattr(args, "no_update", True)

    with caplog.at_level(logging.INFO):
        check_update.install_downloaded_update()

    assert caplog.records == [], "the ordinary case logged something"


def test_an_unmanaged_install_still_installs_what_it_downloaded(
    monkeypatch, staged_release
):
    """The gate must not take the in-app updater away from source installs."""
    from app.check_update import args

    check_update = check_update_module()
    monkeypatch.setattr(args, "no_update", False)
    called = []
    monkeypatch.setattr(check_update, "apply_update", lambda: called.append(True))

    check_update.install_downloaded_update()

    assert called == [True], (
        "a self-updating install stopped installing its own downloads"
    )


def test_a_writable_application_tree_survives_a_stale_release(
    monkeypatch, staged_release, caplog
):
    """The real bite, through the real extractor rather than a mock.

    Before the gate this overwrote bazarr.py and then deleted keep_me.txt,
    because update_cleaner removes whatever the archive does not contain. On a
    development container that tree is the operator's own checkout.
    """
    from app.check_update import args

    check_update = check_update_module()
    monkeypatch.setattr(args, "no_update", True)

    with caplog.at_level(logging.DEBUG):
        check_update.install_downloaded_update()

    assert (
        staged_release.app_root / "bazarr.py"
    ).read_text() == "the installed copy\n", (
        "a queued release overwrote the application tree on an externally managed install"
    )
    assert (staged_release.app_root / "keep_me.txt").exists(), (
        "the upgrade leftover cleaner deleted a file that was never ours to delete"
    )
    assert not any("unable to unzip" in record.message for record in caplog.records)


# --- the health check follows the port the supervisor listens on -------------
#
# The supervisor listens on general.port now, so a health check pinned to
# localhost:6767 would call a healthy instance on another port unhealthy, and
# on a shared network namespace it would probe whichever neighbour holds 6767.
# The supervisor writes the port it bound to /tmp/bazarr-supervisor.port (a
# tmpfs under read_only) and every health check reads it, falling back to 6767
# for the moment before the file exists.

PORT_FILE = "/tmp/bazarr-supervisor.port"


def _compose_command(raw, where):
    """Undo Compose's $$ escape, after checking every $ in the file is escaped.

    A bare $ is Compose interpolation: `${port}` would become an empty host
    variable and `$(` is a parse error, so the shell would never see either.
    """
    assert "$" not in raw.replace("$$", ""), (
        f"the health check in {where} has an unescaped $, which Compose interpolates: {raw}"
    )
    return raw.replace("$$", "$")


def _dockerfile_healthcheck():
    match = re.search(r"^HEALTHCHECK [^\n]*\\\n\s+CMD (.+)$", _dockerfile(), re.M)
    assert match, (
        "the Dockerfile no longer has a HEALTHCHECK ... CMD <shell> instruction"
    )
    return match.group(1).strip()


def _compose_healthcheck(service, where):
    test = service["healthcheck"]["test"]
    assert test[0] == "CMD-SHELL", (
        f"{where} no longer runs its health check through a shell"
    )
    return _compose_command(test[1], where)


def _guide_compose():
    import html as html_module

    block = re.search(
        r'<pre\b[^>]*\bid="compose-code"[^>]*><code>(.*?)</code></pre>',
        _guide(),
        re.S,
    )
    assert block, "the getting-started guide no longer has its compose-code block"
    return yaml.safe_load(html_module.unescape(block.group(1)))


def _healthchecks():
    return {
        "Dockerfile": _dockerfile_healthcheck(),
        "docker-compose.yml": _compose_healthcheck(
            _compose()["services"]["bazarr"], "docker-compose.yml"
        ),
        "install.sh": _compose_healthcheck(
            _installer_compose()["services"]["bazarr"], "install.sh"
        ),
        "getting-started guide": _compose_healthcheck(
            _guide_compose()["services"]["bazarr"], "the getting-started guide"
        ),
    }


def _run_healthcheck(command, tmp_path, listening_port, port_file_content):
    """Run a health check command with curl replaced by a stand-in.

    The stand-in answers "running" only on `listening_port`, which plays the
    instance that is up. Everything else is refused, as a dead port would be.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log = tmp_path / "curl.log"
    curl = bin_dir / "curl"
    curl.write_text(
        "#!/bin/sh\n"
        'for arg in "$@"; do url="$arg"; done\n'
        'echo "$url" >> "$CURL_LOG"\n'
        'if [ "$url" = "http://localhost:$HEALTHY_PORT/_supervisor/status" ]; then\n'
        '  echo \'{"state": "running", "stage": "Ready"}\'\n'
        "  exit 0\n"
        "fi\n"
        "exit 7\n"
    )
    curl.chmod(0o755)

    port_file = tmp_path / "supervisor.port"
    if port_file.exists():
        port_file.unlink()
    if port_file_content is not None:
        port_file.write_text(port_file_content)
    if log.exists():
        log.unlink()

    assert PORT_FILE in command, (
        f"the health check does not read {PORT_FILE}: {command}"
    )
    command = command.replace(PORT_FILE, str(port_file))
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "CURL_LOG": str(log),
        "HEALTHY_PORT": str(listening_port),
    }
    result = subprocess.run(
        ["sh", "-c", command], env=env, capture_output=True, text=True, timeout=30
    )
    urls = log.read_text().split() if log.exists() else []
    return result.returncode, urls


@pytest.mark.parametrize(
    "where", ["Dockerfile", "docker-compose.yml", "install.sh", "getting-started guide"]
)
def test_the_health_check_probes_the_port_the_supervisor_bound(where, tmp_path):
    command = _healthchecks()[where]

    rc, urls = _run_healthcheck(command, tmp_path, 6868, "6868\n")
    assert rc == 0, (
        f"{where}: an instance healthy on its configured port 6868 was reported unhealthy"
    )
    assert urls == ["http://localhost:6868/_supervisor/status"]


@pytest.mark.parametrize(
    "where", ["Dockerfile", "docker-compose.yml", "install.sh", "getting-started guide"]
)
def test_a_neighbour_on_6767_does_not_make_a_dead_instance_look_healthy(
    where, tmp_path
):
    command = _healthchecks()[where]

    rc, urls = _run_healthcheck(command, tmp_path, 6767, "6868\n")
    assert rc != 0, (
        f"{where}: this instance (6868) is down, but the check passed because another "
        "instance answers on 6767"
    )
    assert urls == ["http://localhost:6868/_supervisor/status"]


@pytest.mark.parametrize(
    "where", ["Dockerfile", "docker-compose.yml", "install.sh", "getting-started guide"]
)
def test_the_health_check_falls_back_to_6767_before_the_port_file_exists(
    where, tmp_path
):
    command = _healthchecks()[where]

    rc, urls = _run_healthcheck(command, tmp_path, 6767, None)
    assert rc == 0, f"{where}: a default install on 6767 is no longer reported healthy"
    assert urls == ["http://localhost:6767/_supervisor/status"]


@pytest.mark.parametrize(
    "where", ["Dockerfile", "docker-compose.yml", "install.sh", "getting-started guide"]
)
@pytest.mark.parametrize(
    "content",
    [
        # Unquoted, this would hand root's curl a config file of the writer's
        # choosing.
        "6767/_supervisor/status --config /config/evil http://localhost:6767\n",
        "6767 6868\n",
        "localhost:6767\n",
        "-1\n",
        "",
    ],
)
def test_a_port_file_that_is_not_a_port_number_fails_the_check_without_calling_curl(
    where, content, tmp_path
):
    # The health check runs as root (the image has no USER; the entrypoint
    # drops to PUID), while the port file sits in /tmp where the
    # app user, and so a provider plugin, can rewrite it.
    command = _healthchecks()[where]

    rc, urls = _run_healthcheck(command, tmp_path, 6767, content)

    assert rc != 0, f"{where}: a port file holding {content!r} passed the health check"
    assert urls == [], f"{where}: curl ran with a port file holding {content!r}"
    assert '"http://localhost:$port/_supervisor/status"' in command, (
        f"{where}: the probed URL is not quoted: {command}"
    )


def test_no_health_check_is_pinned_to_6767_any_more():
    for name in (
        "Dockerfile",
        "docker-compose.yml",
        "README.md",
        os.path.join("site", "install.sh"),
        os.path.join("site", "guides", "getting-started.html"),
    ):
        with open(os.path.join(ROOT, name)) as handle:
            assert "localhost:6767/_supervisor" not in handle.read(), (
                f"{name} still probes a fixed port 6767, which is not this instance on a "
                "non-default general.port"
            )


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "http://github.com/LavX/bazarr-binaries/raw/master/ffmpeg",
        "https://127.0.0.1/ffmpeg",
        "https://10.0.0.1/ffmpeg",
        "https://169.254.169.254/latest/meta-data/",
        "https://evil.example/ffmpeg",
    ],
)
def test_get_binary_rejects_untrusted_urls_and_redirects(
    monkeypatch, tmp_path, bad_url
):
    from utilities import binaries

    _stub_binary(monkeypatch, tmp_path, b"bin")
    monkeypatch.setattr(
        binaries,
        "get_binaries_from_json",
        lambda: [
            {
                "system": "Linux",
                "machine": "x86_64",
                "directory": "ffmpeg",
                "name": "ffmpeg",
                "checksum": "abc",
                "url": bad_url,
            }
        ],
    )

    requested = []
    monkeypatch.setattr(
        binaries.requests, "get", lambda url, *a, **kw: requested.append(url)
    )

    with pytest.raises(binaries.BinaryNotFound):
        binaries.get_binary("ffmpeg")
    assert requested == []

    # Untrusted redirect target from github.com must also be rejected.
    monkeypatch.setattr(
        binaries,
        "get_binaries_from_json",
        lambda: [
            {
                "system": "Linux",
                "machine": "x86_64",
                "directory": "ffmpeg",
                "name": "ffmpeg",
                "checksum": "abc",
                "url": "https://github.com/LavX/bazarr-binaries/raw/master/bin/Linux/x86_64/ffmpeg/ffmpeg",
            }
        ],
    )
    monkeypatch.setattr(
        binaries.requests,
        "get",
        lambda url, *a, **kw: SimpleNamespace(
            status_code=302, headers={"Location": bad_url}
        ),
    )

    with pytest.raises(binaries.BinaryNotFound):
        binaries.get_binary("ffmpeg")


def test_get_binary_rejects_checksum_mismatch_without_writing_file(
    monkeypatch, tmp_path
):
    from utilities import binaries

    good_payload = b"#!/bin/sh\nexit 0\n"
    tampered_payload = b"#!/bin/sh\necho pwned\n"
    _stub_binary(monkeypatch, tmp_path, good_payload)

    monkeypatch.setattr(
        binaries.requests,
        "get",
        lambda url, *a, **kw: SimpleNamespace(content=tampered_payload),
    )

    with pytest.raises(binaries.BinaryNotFound):
        binaries.get_binary("ffmpeg")

    exe = (
        tmp_path
        / "config"
        / "managed"
        / "bin"
        / "Linux"
        / "x86_64"
        / "ffmpeg"
        / "ffmpeg"
    )
    assert not exe.exists(), "tampered binary must never be written or made executable"
