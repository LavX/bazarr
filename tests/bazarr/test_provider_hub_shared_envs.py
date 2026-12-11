# coding=utf-8
"""Plugins with the same dependencies share one environment.

The environment key is a fingerprint of the dependency set. Environments built
before sharing existed are adopted where they are, boot never runs pip, and an
environment is removed only when no installation points at it.
"""

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import provider_hub.venv as venvmod
from provider_hub import env_registry
from provider_hub.state import load_state, save_state
from provider_hub.venv import PluginEnvironment, environment_fingerprint, pin_scope

pytestmark = pytest.mark.usefixtures("own_process_candidates")

REQ_A = SimpleNamespace(pip_line="alpha==1.0 --hash=sha256:" + "a" * 64)
REQ_B = SimpleNamespace(pip_line="beta==2.0 --hash=sha256:" + "b" * 64)


def _manifest(provider_id, requirements, version="1.0.0"):
    return SimpleNamespace(
        provider_id=provider_id,
        version=version,
        dependency_requirements=tuple(requirements),
    )


@pytest.fixture
def hub(tmp_path, monkeypatch):
    root = tmp_path / "provider_hub"
    root.mkdir()
    monkeypatch.setenv("BAZARR_PROVIDER_HUB_STATE", str(root / "state.json"))
    return root


@pytest.fixture
def no_subprocess(monkeypatch):
    calls = []

    def refuse(cmd, **kwargs):
        calls.append(cmd)
        raise AssertionError(f"unexpected subprocess call: {cmd}")

    monkeypatch.setattr(venvmod.subprocess, "run", refuse)
    return calls


def _legacy_env(
    root, provider_id, requirements, version="1.0.0", old_fp="0ldf1ngerprint0"
):
    """An environment as the per-provider layout left it on disk."""
    env = root / "envs" / provider_id / version / old_fp
    (env / "bin").mkdir(parents=True)
    (env / "bin" / "python").write_text("", encoding="utf-8")
    (env / "pyvenv.cfg").write_text(
        f"home = /usr/bin\nversion = {sys.version_info.major}.{sys.version_info.minor}.0\n",
        encoding="utf-8",
    )
    if requirements:
        (env / "requirements.txt").write_text(
            "\n".join(item.pip_line for item in requirements) + "\n", encoding="utf-8"
        )
    return env


def _hub_bundle(provider_id="alpha"):
    """A bundle directory where the hub keeps them, for the hub the test state file belongs to."""
    import os

    path = (
        Path(os.environ["BAZARR_PROVIDER_HUB_STATE"]).parent
        / "bundles"
        / provider_id
        / "1.0.0"
        / "c"
    )
    path.mkdir(parents=True, exist_ok=True)
    return str(path)


def _row(provider_id, env=None, requirements=(), active_path=None):
    active_path = active_path or _hub_bundle(provider_id)
    return {
        "provider_id": provider_id,
        "active_version": "1.0.0",
        "state": "active",
        "pending_restart": False,
        "active_path": active_path,
        "python_path": str(env / "bin" / "python") if env else None,
        "manifest": {"requirements": [item.pip_line for item in requirements]},
        "last_error": None,
    }


def _validate(row, staged):
    lines = row["manifest"]["requirements"]
    return _manifest(
        row["provider_id"], [SimpleNamespace(pip_line=line) for line in lines]
    )


def _never_probe(manifest, bundle, python):
    raise AssertionError("the probe must not run")


def _state_with(*rows):
    state = load_state()
    state["installations"] = {row["provider_id"]: row for row in rows}
    save_state(state)


def test_fingerprint_ignores_provider_id_version_and_order():
    first = environment_fingerprint(_manifest("one", [REQ_A, REQ_B], "1.0.0"))
    second = environment_fingerprint(_manifest("two", [REQ_B, REQ_A], "9.9.9"))
    assert first == second
    assert first != environment_fingerprint(_manifest("one", [REQ_A]))


def test_old_environment_is_adopted_in_place(hub, no_subprocess):
    env = _legacy_env(hub, "alpha", [REQ_A])
    _state_with(_row("alpha", env, [REQ_A]))

    summary = env_registry.reconcile_environments(
        validate=_validate, probe=_never_probe
    )

    state = load_state()
    fingerprint = environment_fingerprint(_manifest("alpha", [REQ_A]))
    assert state["plugin_envs"] == {fingerprint: {"path": str(env)}}
    assert summary["adopted"] == ["alpha"]
    # Not moved, not rebuilt, still what the installation runs.
    assert state["installations"]["alpha"]["python_path"] == str(env / "bin" / "python")
    assert (env / "bin" / "python").exists()
    assert not state["installations"]["alpha"].get("needs_repair")
    assert no_subprocess == []


def test_environment_with_other_requirements_is_not_adopted(hub, no_subprocess):
    env = _legacy_env(hub, "alpha", [REQ_B])
    _state_with(_row("alpha", env, [REQ_A]))

    env_registry.reconcile_environments(validate=_validate, probe=_never_probe)

    state = load_state()
    assert state["plugin_envs"] == {}
    # It keeps running on what it has: nothing is flagged, nothing is touched.
    assert state["installations"]["alpha"]["python_path"] == str(env / "bin" / "python")
    assert not state["installations"]["alpha"].get("needs_repair")


def test_two_plugins_with_the_same_dependencies_share_one_environment(hub, monkeypatch):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[1:3] == ["-m", "venv"]:
            target = Path(cmd[3])
            (target / "bin").mkdir(parents=True, exist_ok=True)
            (target / "bin" / "python").write_text("", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(venvmod.subprocess, "run", fake_run)
    environment = PluginEnvironment(hub)

    first_path = environment.install(_manifest("alpha", [REQ_A]))
    state = load_state()
    env_registry.register_environment(
        state, environment_fingerprint(_manifest("alpha", [REQ_A])), first_path
    )
    save_state(state)
    pip_installs_after_first = [c for c in calls if c[1:4] == ["-m", "pip", "install"]]
    calls.clear()

    second_path = environment.install(
        _manifest("beta_plugin", [REQ_A], version="7.1.0")
    )

    assert second_path == first_path
    assert first_path.parent == hub / "shared_envs"
    assert len(pip_installs_after_first) == 1
    # The second plugin runs no venv creation and no pip install, only a local consistency check.
    assert [
        c
        for c in calls
        if c[1:3] == ["-m", "venv"] or c[1:4] == ["-m", "pip", "install"]
    ] == []


def test_different_dependencies_get_a_separate_environment(hub, monkeypatch):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[1:3] == ["-m", "venv"]:
            target = Path(cmd[3])
            (target / "bin").mkdir(parents=True, exist_ok=True)
            (target / "bin" / "python").write_text("", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(venvmod.subprocess, "run", fake_run)
    environment = PluginEnvironment(hub)

    first = environment.install(_manifest("alpha", [REQ_A]))
    state = load_state()
    env_registry.register_environment(
        state, environment_fingerprint(_manifest("alpha", [REQ_A])), first
    )
    save_state(state)
    calls.clear()

    second = environment.install(_manifest("alpha", [REQ_A, REQ_B]))

    assert second != first
    # The first environment's interpreter is never used to install anything.
    first_python = str(first / "bin" / "python")
    assert [
        c for c in calls if c[0] == first_python and c[1:4] == ["-m", "pip", "install"]
    ] == []
    assert (first / "requirements.txt").read_text(
        encoding="utf-8"
    ).strip() == REQ_A.pip_line


def test_missing_environment_is_flagged_at_boot_without_pip(hub, no_subprocess):
    gone = hub / "envs" / "alpha" / "1.0.0" / "missing"
    _state_with(_row("alpha", gone, [REQ_A]), _row("noenv", None, []))

    summary = env_registry.reconcile_environments(
        validate=_validate, probe=_never_probe
    )

    state = load_state()
    for provider_id in ("alpha", "noenv"):
        row = state["installations"][provider_id]
        assert row["needs_repair"] is True
        assert row["last_error"] == env_registry.NEEDS_REPAIR_MESSAGE
    assert sorted(summary["needs_repair"]) == ["alpha", "noenv"]
    assert not (hub / "shared_envs").exists()
    assert no_subprocess == []


def test_flag_clears_when_the_environment_is_back(hub, no_subprocess):
    env = _legacy_env(hub, "alpha", [REQ_A])
    row = _row("alpha", env, [REQ_A])
    row["needs_repair"] = True
    row["last_error"] = env_registry.NEEDS_REPAIR_MESSAGE
    _state_with(row)

    env_registry.reconcile_environments(validate=_validate, probe=_never_probe)

    row = load_state()["installations"]["alpha"]
    assert "needs_repair" not in row
    assert row["last_error"] is None


def test_duplicate_environment_is_repointed_only_after_the_probe_passes(
    hub, no_subprocess
):
    first = _legacy_env(hub, "alpha", [REQ_A], old_fp="fp1")
    second = _legacy_env(hub, "beta_plugin", [REQ_A], old_fp="fp2")
    _state_with(_row("alpha", first, [REQ_A]), _row("beta_plugin", second, [REQ_A]))
    probed = []

    def probe(manifest, bundle, python):
        probed.append((manifest.provider_id, python))

    summary = env_registry.reconcile_environments(validate=_validate, probe=probe)

    state = load_state()
    assert probed == [("beta_plugin", first / "bin" / "python")]
    assert summary["repointed"] == ["beta_plugin"]
    assert state["installations"]["beta_plugin"]["python_path"] == str(
        first / "bin" / "python"
    )
    # Repointing deletes nothing at boot; the old directory waits for the cleanup.
    assert second.exists()
    removed = env_registry.cleanup_environments(hub)
    assert removed == [str(second)]
    assert not second.exists()
    assert first.exists()


def test_old_environment_is_kept_when_the_probe_fails(hub, no_subprocess):
    first = _legacy_env(hub, "alpha", [REQ_A], old_fp="fp1")
    second = _legacy_env(hub, "beta_plugin", [REQ_A], old_fp="fp2")
    _state_with(_row("alpha", first, [REQ_A]), _row("beta_plugin", second, [REQ_A]))

    def failing_probe(manifest, bundle, python):
        raise RuntimeError("import failed")

    summary = env_registry.reconcile_environments(
        validate=_validate, probe=failing_probe
    )

    state = load_state()
    assert summary["kept"] == ["beta_plugin"]
    assert state["installations"]["beta_plugin"]["python_path"] == str(
        second / "bin" / "python"
    )
    assert env_registry.cleanup_environments(hub) == []
    assert second.exists()


def test_cleanup_removes_only_unreferenced_environments(hub):
    kept = hub / "shared_envs" / "kept"
    orphan = hub / "shared_envs" / "orphan"
    pinned = hub / "shared_envs" / "pinned"
    for env in (kept, orphan, pinned):
        (env / "bin").mkdir(parents=True)
        (env / "bin" / "python").write_text("", encoding="utf-8")
    state = load_state()
    state["plugin_envs"] = {
        name: {"path": str(hub / "shared_envs" / name)}
        for name in ("kept", "orphan", "pinned")
    }
    state["installations"] = {"alpha": _row("alpha", kept, [])}
    state["installations"]["alpha"]["staged_python_path"] = None
    save_state(state)

    with pin_scope():
        venvmod._pin(pinned)
        removed = env_registry.cleanup_environments(hub)
    assert removed == [str(orphan)]
    assert kept.exists() and pinned.exists() and not orphan.exists()
    assert set(load_state()["plugin_envs"]) == {"kept", "pinned"}

    # The pin is gone with its scope, and a staged reference counts as a reference.
    state = load_state()
    state["installations"]["alpha"]["staged_python_path"] = str(
        pinned / "bin" / "python"
    )
    save_state(state)
    assert env_registry.cleanup_environments(hub) == []
    state["installations"]["alpha"]["staged_python_path"] = None
    state["installations"]["alpha"]["python_path"] = None
    save_state(state)
    assert sorted(env_registry.cleanup_environments(hub)) == sorted(
        [str(kept), str(pinned)]
    )
    assert load_state()["plugin_envs"] == {}


def _fake_run_that_builds(calls):
    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[1:3] == ["-m", "venv"]:
            target = Path(cmd[3])
            (target / "bin").mkdir(parents=True, exist_ok=True)
            (target / "bin" / "python").write_text("", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0)

    return fake_run


@pytest.mark.parametrize(
    "failure",
    [
        subprocess.CalledProcessError(1, "pip"),
        subprocess.TimeoutExpired("pip", 60),
    ],
)
def test_a_broken_shared_environment_is_replaced_never_modified(
    hub, monkeypatch, failure
):
    manifest = _manifest("alpha", [REQ_A])
    old = hub / "shared_envs" / "recorded"
    (old / "bin").mkdir(parents=True)
    (old / "bin" / "python").write_text("", encoding="utf-8")
    state = load_state()
    state["plugin_envs"] = {environment_fingerprint(manifest): {"path": str(old)}}
    save_state(state)
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[0] == str(old / "bin" / "python"):
            raise failure
        if cmd[1:3] == ["-m", "venv"]:
            target = Path(cmd[3])
            (target / "bin").mkdir(parents=True, exist_ok=True)
            (target / "bin" / "python").write_text("", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(venvmod.subprocess, "run", fake_run)

    built = PluginEnvironment(hub).install(manifest)

    assert built != old
    assert built.parent == hub / "shared_envs"
    assert built.name.startswith(environment_fingerprint(manifest) + "-")
    # The live environment only ever saw the consistency check.
    assert [c[1:] for c in calls if c[0] == str(old / "bin" / "python")] == [
        ["-m", "pip", "check"]
    ]
    assert any(
        c[0] == str(built / "bin" / "python") and c[1:4] == ["-m", "pip", "install"]
        for c in calls
    )

    # Recording the new one frees the old one for the next cleanup.
    state = load_state()
    env_registry.register_environment(state, environment_fingerprint(manifest), built)
    state["installations"] = {"alpha": _row("alpha", built, [REQ_A])}
    save_state(state)
    assert env_registry.cleanup_environments(hub) == [str(old)]
    assert built.exists()


def test_a_recorded_directory_without_an_interpreter_is_never_rebuilt_in_place(
    hub, monkeypatch
):
    manifest = _manifest("alpha", [REQ_A])
    gone = hub / "shared_envs" / "recorded"
    (gone / "lib").mkdir(parents=True)
    (gone / "lib" / "package.py").write_text(
        "running workers may still import this", encoding="utf-8"
    )
    state = load_state()
    state["plugin_envs"] = {environment_fingerprint(manifest): {"path": str(gone)}}
    save_state(state)
    calls = []
    monkeypatch.setattr(venvmod.subprocess, "run", _fake_run_that_builds(calls))

    built = PluginEnvironment(hub).install(manifest)

    assert built != gone
    assert built.parent == hub / "shared_envs"
    assert built.name.startswith(environment_fingerprint(manifest) + "-")
    assert (built / "bin" / "python").exists()
    # The original directory is exactly as it was: nothing was built into it.
    assert sorted(path.name for path in gone.rglob("*")) == ["lib", "package.py"]
    assert not any(
        str(gone) in call or str(gone / "bin" / "python") in call for call in calls
    )


def test_two_concurrent_first_installs_of_one_dependency_set_build_once(
    hub, monkeypatch
):
    import threading
    import time

    manifest_one = _manifest("alpha", [REQ_A])
    manifest_two = _manifest("beta_plugin", [REQ_A], version="3.0.0")
    calls = []
    guard = threading.Lock()

    def slow_run(cmd, **kwargs):
        with guard:
            calls.append(list(cmd))
        if cmd[1:3] == ["-m", "venv"]:
            target = Path(cmd[3])
            (target / "bin").mkdir(parents=True, exist_ok=True)
            (target / "bin" / "python").write_text("", encoding="utf-8")
            time.sleep(0.2)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(venvmod.subprocess, "run", slow_run)
    environment = PluginEnvironment(hub)
    results = {}
    errors = []

    def install(name, manifest):
        try:
            with pin_scope():
                results[name] = environment.install(manifest)
                time.sleep(0.3)
        except Exception as error:
            errors.append(error)

    threads = [
        threading.Thread(target=install, args=("one", manifest_one)),
        threading.Thread(target=install, args=("two", manifest_two)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert not errors
    assert (
        results["one"]
        == results["two"]
        == hub / "shared_envs" / environment_fingerprint(manifest_one)
    )
    pip_installs = [call for call in calls if call[1:4] == ["-m", "pip", "install"]]
    venv_creations = [call for call in calls if call[1:3] == ["-m", "venv"]]
    assert len(pip_installs) == 1
    assert len(venv_creations) == 1


def test_an_unfinished_canonical_directory_is_not_built_into(hub, monkeypatch):
    manifest = _manifest("alpha", [REQ_A])
    canonical = hub / "shared_envs" / environment_fingerprint(manifest)
    (canonical / "bin").mkdir(parents=True)
    (canonical / "bin" / "python").write_text("", encoding="utf-8")
    calls = []
    monkeypatch.setattr(venvmod.subprocess, "run", _fake_run_that_builds(calls))

    built = PluginEnvironment(hub).install(manifest)

    assert built != canonical
    assert not any(
        str(canonical) in call or str(canonical / "bin" / "python") in call
        for call in calls
    )


def test_a_recorded_path_outside_the_hub_is_ignored(hub, tmp_path, monkeypatch):
    manifest = _manifest("alpha", [REQ_A])
    outside = tmp_path / "elsewhere"
    (outside / "bin").mkdir(parents=True)
    (outside / "bin" / "python").write_text("", encoding="utf-8")
    state = load_state()
    state["plugin_envs"] = {environment_fingerprint(manifest): {"path": str(outside)}}
    save_state(state)
    calls = []
    monkeypatch.setattr(venvmod.subprocess, "run", _fake_run_that_builds(calls))

    built = PluginEnvironment(hub).install(manifest)

    assert built == hub / "shared_envs" / environment_fingerprint(manifest)
    assert not any(str(outside) in " ".join(c) for c in calls)


def test_reusing_a_recorded_environment_runs_no_install(hub, monkeypatch):
    manifest = _manifest("alpha", [REQ_A])
    env = hub / "shared_envs" / "recorded"
    (env / "bin").mkdir(parents=True)
    (env / "bin" / "python").write_text("", encoding="utf-8")
    state = load_state()
    state["plugin_envs"] = {environment_fingerprint(manifest): {"path": str(env)}}
    save_state(state)
    calls = []
    monkeypatch.setattr(venvmod.subprocess, "run", _fake_run_that_builds(calls))

    with pin_scope():
        assert PluginEnvironment(hub).install(manifest) == env
        # Held by the install in flight: a cleanup leaves it, though nothing references it yet.
        assert env_registry.cleanup_environments(hub) == []
    assert [c[1:] for c in calls] == [["-m", "pip", "check"]]
    assert env_registry.cleanup_environments(hub) == [str(env)]


def test_fingerprint_depends_on_architecture_and_abi(monkeypatch):
    import platform
    import sysconfig

    manifest = _manifest("alpha", [REQ_A])
    here = environment_fingerprint(manifest)
    real_machine = platform.machine()
    monkeypatch.setattr(
        platform,
        "machine",
        lambda: "riscv64" if real_machine != "riscv64" else "x86_64",
    )
    assert environment_fingerprint(manifest) != here
    monkeypatch.undo()
    real = sysconfig.get_config_var
    monkeypatch.setattr(
        sysconfig,
        "get_config_var",
        lambda name: "cpython-314t-other" if name == "SOABI" else real(name),
    )
    assert environment_fingerprint(manifest) != here


def _elf_python(env, machine):
    header = bytearray(b"\x7fELF" + b"\x02\x01\x01" + b"\x00" * 9)
    header += (3).to_bytes(2, "little") + machine.to_bytes(2, "little")
    (env / "bin" / "python").write_bytes(bytes(header))


def test_an_environment_built_for_another_architecture_is_not_adopted(
    hub, no_subprocess, monkeypatch
):
    import platform

    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    foreign = _legacy_env(hub, "alpha", [REQ_A], old_fp="fp1")
    _elf_python(foreign, 183)
    native = _legacy_env(hub, "beta_plugin", [REQ_B], old_fp="fp2")
    _elf_python(native, 62)
    _state_with(_row("alpha", foreign, [REQ_A]), _row("beta_plugin", native, [REQ_B]))

    env_registry.reconcile_environments(validate=_validate, probe=_never_probe)

    recorded = {entry["path"] for entry in load_state()["plugin_envs"].values()}
    assert recorded == {str(native)}


def test_cleanup_never_leaves_the_hub_directory(hub, tmp_path):
    outside = tmp_path / "elsewhere"
    (outside / "bin").mkdir(parents=True)
    (outside / "bin" / "python").write_text("", encoding="utf-8")
    state = load_state()
    state["plugin_envs"] = {"x": {"path": str(outside)}}
    save_state(state)

    assert env_registry.cleanup_environments(hub) == []
    assert outside.exists()


def _plain_env(path):
    (path / "bin").mkdir(parents=True)
    (path / "bin" / "python").write_text("", encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "parent", ["envs/plugin", "shared_envs", "envs", "envs/plugin/1.0.0"]
)
def test_a_registry_entry_naming_a_parent_directory_removes_nothing_beneath_it(
    hub, parent
):
    referenced = _plain_env(hub / "envs" / "plugin" / "1.0.0" / "fp")
    pinned = _plain_env(hub / "shared_envs" / "pinned")
    state = load_state()
    state["plugin_envs"] = {"parent": {"path": str(hub / parent)}}
    state["installations"] = {"alpha": _row("alpha", referenced, [])}
    save_state(state)

    with pin_scope():
        venvmod._pin(pinned)
        assert env_registry.cleanup_environments(hub) == []

    assert (referenced / "bin" / "python").exists()
    assert (pinned / "bin" / "python").exists()
    assert (hub / "envs").is_dir() and (hub / "shared_envs").is_dir()


def test_an_unreferenced_parent_entry_is_not_a_deletable_environment(hub):
    inside = _plain_env(hub / "envs" / "plugin" / "1.0.0" / "fp")
    state = load_state()
    state["plugin_envs"] = {"parent": {"path": str(hub / "envs" / "plugin")}}
    save_state(state)

    assert env_registry.cleanup_environments(hub) == []

    # The malformed record protects what lies beneath it rather than taking it out.
    assert inside.exists()
    assert (hub / "envs" / "plugin").is_dir()


def test_the_legacy_sweep_does_not_follow_a_symlinked_ancestor_out_of_the_hub(
    hub, tmp_path
):
    outside = tmp_path / "elsewhere"
    victim = _plain_env(outside / "1.0.0" / "fp")
    (hub / "envs").mkdir()
    (hub / "envs" / "plugin").symlink_to(outside, target_is_directory=True)

    assert env_registry.cleanup_environments(hub) == []

    assert (victim / "bin" / "python").exists()


def test_a_symlinked_container_directory_is_not_swept(hub, tmp_path):
    outside = tmp_path / "elsewhere"
    victim = _plain_env(outside / "fp")
    (hub / "shared_envs").symlink_to(outside, target_is_directory=True)

    assert env_registry.cleanup_environments(hub) == []

    assert (victim / "bin" / "python").exists()


def test_a_registry_entry_behind_a_symlinked_ancestor_is_not_removed(hub, tmp_path):
    outside = tmp_path / "elsewhere"
    victim = _plain_env(outside / "fp")
    (hub / "shared_envs").symlink_to(outside, target_is_directory=True)
    state = load_state()
    state["plugin_envs"] = {"x": {"path": str(hub / "shared_envs" / "fp")}}
    save_state(state)

    assert env_registry.cleanup_environments(hub) == []

    assert (victim / "bin" / "python").exists()


def test_a_symlink_where_an_environment_should_be_is_left_alone(hub, tmp_path):
    outside = _plain_env(tmp_path / "elsewhere" / "fp")
    (hub / "shared_envs").mkdir()
    (hub / "shared_envs" / "link").symlink_to(outside, target_is_directory=True)

    assert env_registry.cleanup_environments(hub) == []

    assert (outside / "bin" / "python").exists()
    assert (hub / "shared_envs" / "link").is_symlink()


def test_a_stopped_install_removes_nothing_outside_the_hub(hub, tmp_path):
    from provider_hub.service import _discard_stopped_install

    outside = _plain_env(tmp_path / "elsewhere" / "fp")
    link = hub / "shared_envs"
    link.symlink_to(outside.parent, target_is_directory=True)
    sibling = tmp_path / "provider_hub_sibling"
    sibling.mkdir()

    with pin_scope():
        _discard_stopped_install([outside, link / "fp", sibling, hub])

    assert (outside / "bin" / "python").exists()
    assert sibling.exists() and hub.exists()


def test_a_stopped_install_removes_a_bundle_inside_the_hub(hub):
    from provider_hub.service import _discard_stopped_install

    bundle = hub / "bundles" / "alpha" / "1.0.0"
    bundle.mkdir(parents=True)
    (bundle / "provider.py").write_text("", encoding="utf-8")

    with pin_scope():
        _discard_stopped_install([bundle])

    assert not bundle.exists()


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


def _recorded_intact(hub, manifest):
    env = hub / "shared_envs" / "recorded"
    (env / "bin").mkdir(parents=True)
    (env / "bin" / "python").write_text("", encoding="utf-8")
    state = load_state()
    state["plugin_envs"] = {environment_fingerprint(manifest): {"path": str(env)}}
    save_state(state)
    return env


def test_the_reuse_check_is_bounded_by_the_remaining_install_budget(hub, monkeypatch):
    manifest = _manifest("alpha", [REQ_A])
    env = _recorded_intact(hub, manifest)
    timeouts = []

    def fake_run(cmd, **kwargs):
        timeouts.append((cmd[0], kwargs.get("timeout")))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(venvmod.subprocess, "run", fake_run)

    assert PluginEnvironment(hub).install(manifest, timeout=5) == env
    assert len(timeouts) == 1 and timeouts[0][1] <= 5


def test_a_failed_reuse_check_does_not_restart_the_install_budget(hub, monkeypatch):
    manifest = _manifest("alpha", [REQ_A])
    old = _recorded_intact(hub, manifest)
    clock = _Clock()
    monkeypatch.setattr(venvmod, "time", clock)
    timeouts = []

    def fake_run(cmd, **kwargs):
        timeouts.append(kwargs.get("timeout"))
        if cmd[0] == str(old / "bin" / "python"):
            clock.now += 4
            raise subprocess.CalledProcessError(1, "pip")
        if cmd[1:3] == ["-m", "venv"]:
            target = Path(cmd[3])
            (target / "bin").mkdir(parents=True, exist_ok=True)
            (target / "bin" / "python").write_text("", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(venvmod.subprocess, "run", fake_run)

    PluginEnvironment(hub).install(manifest, timeout=5)

    # The check used 4 of the 5 seconds, so every build step gets what is left.
    assert all(value <= 1.0 + 1e-9 for value in timeouts[1:])
    assert len(timeouts) > 1


def test_a_reuse_check_that_spends_the_budget_stops_the_install(hub, monkeypatch):
    manifest = _manifest("alpha", [REQ_A])
    old = _recorded_intact(hub, manifest)
    clock = _Clock()
    monkeypatch.setattr(venvmod, "time", clock)
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        clock.now += 6
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))

    monkeypatch.setattr(venvmod.subprocess, "run", fake_run)

    with pytest.raises(venvmod.PluginEnvironmentError, match="time budget"):
        PluginEnvironment(hub).install(manifest, timeout=5)

    assert [c[0] for c in calls] == [str(old / "bin" / "python")]


def test_an_environment_with_packages_is_not_adopted_as_an_empty_one(
    hub, no_subprocess
):
    mispointed = _legacy_env(hub, "alpha", [REQ_A])
    bare = _legacy_env(hub, "beta_plugin", [])
    _state_with(_row("alpha", mispointed, []), _row("beta_plugin", bare, []))

    env_registry.reconcile_environments(validate=_validate, probe=_never_probe)

    recorded = {entry["path"] for entry in load_state()["plugin_envs"].values()}
    # No requirements file is accepted for an empty set; one that lists packages is not.
    assert recorded == {str(bare)}


MALFORMED_STATES = [
    "null",
    "[]",
    '"text"',
    "42",
    "{}",
    '{"installations": null}',
    '{"installations": []}',
    '{"installations": {"alpha": 5}}',
    '{"installations": {"alpha": {"python_path": 7}}}',
    '{"installations": {}, "plugin_envs": []}',
    "{not json",
    None,
]


def _two_environments(hub):
    shared = _plain_env(hub / "shared_envs" / "recorded")
    legacy = _plain_env(hub / "envs" / "alpha" / "1.0.0" / "fp")
    return shared, legacy


@pytest.mark.parametrize("document", MALFORMED_STATES)
def test_cleanup_deletes_nothing_when_the_state_cannot_be_read(hub, document):
    shared, legacy = _two_environments(hub)
    state_file = hub / "state.json"
    if document is not None:
        state_file.write_text(document, encoding="utf-8")

    assert env_registry.cleanup_environments(hub) == []

    assert (shared / "bin" / "python").exists() and (legacy / "bin" / "python").exists()
    # The unreadable document is left as it was, not rewritten as an empty default.
    assert state_file.exists() is (document is not None)
    if document is not None:
        assert state_file.read_text(encoding="utf-8") == document


@pytest.mark.parametrize(
    "document", [item for item in MALFORMED_STATES if item is not None]
)
def test_a_stopped_install_keeps_a_recorded_environment_when_the_state_cannot_be_read(
    hub, document
):
    recorded = _plain_env(hub / "shared_envs" / "recorded")
    (hub / "state.json").write_text(document, encoding="utf-8")

    assert env_registry.discard_if_unused(hub, recorded) is False

    assert (recorded / "bin" / "python").exists()


@pytest.mark.parametrize("document", ["null", "[]", '"text"', "42", "{not json"])
def test_boot_reconcile_leaves_an_unreadable_state_alone(hub, no_subprocess, document):
    _legacy_env(hub, "alpha", [REQ_A])
    (hub / "state.json").write_text(document, encoding="utf-8")

    summary = env_registry.reconcile_environments(
        validate=_validate, probe=_never_probe
    )

    assert summary == {"adopted": [], "repointed": [], "needs_repair": [], "kept": []}
    assert (hub / "state.json").read_text(encoding="utf-8") == document


CORRUPT_ROOTS = [
    "null",
    "[]",
    '"text"',
    "42",
    "{not json",
    "{}",
    '{"catalog_entries": {}, "jobs": [], "plugin_envs": {}}',
    '{"installations": null, "jobs": []}',
    '{"installations": []}',
]


@pytest.mark.parametrize("document", CORRUPT_ROOTS)
def test_a_writer_never_overwrites_an_unreadable_state_and_cleanup_then_deletes_nothing(
    hub, document
):
    from provider_hub.state import StateCorruptError, corrupt_copies, mutate_state

    shared, legacy = _two_environments(hub)
    state_file = hub / "state.json"
    state_file.write_text(document, encoding="utf-8")

    for _ in range(2):
        with pytest.raises(StateCorruptError):
            mutate_state(lambda state: state.setdefault("jobs", []).append("x"))

    assert state_file.read_text(encoding="utf-8") == document
    copies = corrupt_copies()
    # One copy for one distinct damaged document, with its exact content, never moved or deleted.
    assert len(copies) == 1 and copies[0].read_text(encoding="utf-8") == document
    assert env_registry.cleanup_environments(hub) == []
    assert (shared / "bin" / "python").exists() and (legacy / "bin" / "python").exists()
    assert copies[0].exists()


def test_a_recreated_empty_state_does_not_unlock_cleanup_while_a_damaged_copy_is_kept(
    hub,
):
    from provider_hub.state import corrupt_copies, mutate_state

    shared, legacy = _two_environments(hub)
    state_file = hub / "state.json"
    state_file.write_text("null", encoding="utf-8")
    with pytest.raises(ValueError):
        mutate_state(lambda state: None)
    # Someone clears the broken file; the next writer starts from the default, a valid empty inventory.
    state_file.unlink()
    mutate_state(lambda state: None)
    assert load_state()["installations"] == {}

    assert env_registry.cleanup_environments(hub) == []
    assert (shared / "bin" / "python").exists() and (legacy / "bin" / "python").exists()

    # Once an operator has removed the copy, cleanup works again.
    for copy in corrupt_copies():
        copy.unlink()
    assert sorted(env_registry.cleanup_environments(hub)) == sorted(
        [str(shared), str(legacy)]
    )


def test_a_missing_state_file_starts_from_the_default_and_the_recovery_path_keeps_a_copy(
    hub,
):
    from provider_hub.state import corrupt_copies, mutate_state

    mutate_state(lambda state: state.update(marker=1))
    assert load_state()["marker"] == 1
    assert corrupt_copies() == []

    (hub / "state.json").write_text("[]", encoding="utf-8")
    mutate_state(lambda state: state.update(marker=2), recover_corrupt=True)
    assert load_state()["marker"] == 2
    assert [copy.read_text(encoding="utf-8") for copy in corrupt_copies()] == ["[]"]


@pytest.mark.parametrize("document", ["{}", '{"catalog_entries": {}, "jobs": []}'])
def test_boot_reconcile_and_cleanup_do_not_turn_a_document_without_an_inventory_into_an_empty_one(
    hub, no_subprocess, document
):
    from provider_hub.state import corrupt_copies

    shared, legacy = _two_environments(hub)
    (hub / "state.json").write_text(document, encoding="utf-8")

    summary = env_registry.reconcile_environments(
        validate=_validate, probe=_never_probe
    )
    removed = env_registry.cleanup_environments(hub)

    assert summary == {"adopted": [], "repointed": [], "needs_repair": [], "kept": []}
    assert removed == []
    assert (hub / "state.json").read_text(encoding="utf-8") == document
    assert len(corrupt_copies()) == 1
    assert (shared / "bin" / "python").exists() and (legacy / "bin" / "python").exists()


def test_a_symlinked_environment_container_is_never_reused_or_built_into(
    hub, tmp_path, monkeypatch
):
    manifest = _manifest("alpha", [REQ_A])
    outside = tmp_path / "elsewhere"
    canonical = outside / environment_fingerprint(manifest)
    _plain_env(canonical)
    (canonical / venvmod.COMPLETE_MARKER).write_text("", encoding="utf-8")
    recorded = _plain_env(outside / "recorded")
    (hub / "shared_envs").symlink_to(outside, target_is_directory=True)
    state = load_state()
    state["plugin_envs"] = {
        environment_fingerprint(manifest): {
            "path": str(hub / "shared_envs" / "recorded")
        }
    }
    save_state(state)
    calls = []
    monkeypatch.setattr(venvmod.subprocess, "run", _fake_run_that_builds(calls))

    with pytest.raises(venvmod.PluginEnvironmentError):
        PluginEnvironment(hub).install(manifest)

    # Neither the finished environment outside the hub nor the recorded one was used or touched.
    assert calls == []
    assert sorted(path.name for path in outside.iterdir()) == sorted(
        [canonical.name, recorded.name]
    )


def test_boot_reconcile_ignores_an_interpreter_outside_the_hub(
    hub, tmp_path, no_subprocess
):
    outside_root = tmp_path / "elsewhere"
    outside = _legacy_env(outside_root, "alpha", [REQ_A])
    _state_with(_row("alpha", outside, [REQ_A]))

    summary = env_registry.reconcile_environments(
        validate=_validate, probe=_never_probe
    )

    assert summary == {"adopted": [], "repointed": [], "needs_repair": [], "kept": []}
    state = load_state()
    assert state["plugin_envs"] == {}
    assert state["installations"]["alpha"]["python_path"] == str(
        outside / "bin" / "python"
    )


def test_boot_reconcile_ignores_an_interpreter_reached_through_a_symlink(
    hub, tmp_path, no_subprocess
):
    outside = _legacy_env(tmp_path / "elsewhere", "alpha", [REQ_A])
    (hub / "envs").symlink_to(tmp_path / "elsewhere" / "envs", target_is_directory=True)
    through_link = hub / "envs" / "alpha" / "1.0.0" / "0ldf1ngerprint0"
    assert (through_link / "bin" / "python").exists()
    _state_with(_row("alpha", through_link, [REQ_A]))

    summary = env_registry.reconcile_environments(
        validate=_validate, probe=_never_probe
    )

    assert summary["adopted"] == [] and load_state()["plugin_envs"] == {}
    assert (outside / "bin" / "python").exists()


def test_boot_reconcile_never_probes_or_adopts_a_recorded_environment_outside_the_hub(
    hub, tmp_path, no_subprocess
):
    outside = _legacy_env(tmp_path / "elsewhere", "recorded", [REQ_A])
    inside = _legacy_env(hub, "alpha", [REQ_A])
    state = load_state()
    state["plugin_envs"] = {
        environment_fingerprint(_manifest("alpha", [REQ_A])): {"path": str(outside)}
    }
    state["installations"] = {"alpha": _row("alpha", inside, [REQ_A])}
    save_state(state)

    summary = env_registry.reconcile_environments(
        validate=_validate, probe=_never_probe
    )

    # The record outside the hub is not trusted as the shared environment; the hub's own one is adopted.
    assert summary["adopted"] == ["alpha"]
    assert load_state()["plugin_envs"] == {
        environment_fingerprint(_manifest("alpha", [REQ_A])): {"path": str(inside)}
    }


def test_an_interpreter_outside_the_hub_is_not_run_by_the_test_activation_or_registration(
    hub, tmp_path, monkeypatch
):
    from provider_hub import service
    from provider_hub.registry import register_active_provider_classes
    from provider_hub.state import active_installations
    from test_provider_hub import _manifest as plugin_manifest

    outside = _legacy_env(tmp_path / "elsewhere", "alpha", [])
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    row = {
        "provider_id": "examplehub",
        "name": "Example",
        "active_version": "1.0.0",
        "active_path": str(bundle),
        "python_path": str(outside / "bin" / "python"),
        "state": "active",
        "pending_restart": False,
        "manifest": plugin_manifest(dependencies={"requirements": []}),
        "config": {},
        "last_error": None,
        "staged_version": "1.1.0",
        "staged_path": str(bundle),
        "staged_python_path": str(outside / "bin" / "python"),
    }
    state = load_state()
    state["installations"] = {"examplehub": row}
    save_state(state)

    def never(*args, **kwargs):
        raise AssertionError("an interpreter outside the hub was run")

    monkeypatch.setattr(service, "ProviderWorkerClient", never)
    monkeypatch.setattr(service, "_smoke_validate_worker", never)

    result = service.test_provider_connection("examplehub")
    assert result["ok"] is False and "hub's environments" in result["message"]
    assert register_active_provider_classes(active_installations()) == []

    row["pending_restart"] = True
    row["state"] = "staged"
    state = load_state()
    state["installations"] = {"examplehub": row}
    save_state(state)
    service.activate_staged_installations()
    assert load_state()["installations"]["examplehub"]["python_path"] == str(
        outside / "bin" / "python"
    )
    assert (
        "hub's environments"
        in load_state()["installations"]["examplehub"]["last_error"]
    )


def _venv_like(env, target):
    """An environment whose interpreter is a normal venv symlink chain: python -> python3 -> the base interpreter."""
    (env / "bin").mkdir(parents=True)
    (env / "bin" / "python3").symlink_to(target)
    (env / "bin" / "python").symlink_to("python3")
    return env


def test_the_normal_venv_symlinks_of_an_interpreter_are_accepted(hub):
    import os
    import sys

    from provider_hub.venv import interpreter_inside_hub

    env = _venv_like(
        hub / "shared_envs" / "fp",
        os.path.realpath(getattr(sys, "_base_executable", sys.executable)),
    )
    assert interpreter_inside_hub(hub, env / "bin" / "python") is True

    inside = hub / "shared_envs" / "inside"
    (inside / "bin").mkdir(parents=True)
    (inside / "bin" / "python3.14").write_text("", encoding="utf-8")
    (inside / "bin" / "python").symlink_to("python3.14")
    assert interpreter_inside_hub(hub, inside / "bin" / "python") is True


def test_an_interpreter_symlink_leading_outside_the_hub_and_the_host_python_is_refused(
    hub, tmp_path
):
    from provider_hub.venv import interpreter_inside_hub

    outside = tmp_path / "elsewhere" / "python"
    outside.parent.mkdir()
    outside.write_text("", encoding="utf-8")
    env = hub / "shared_envs" / "fp"
    (env / "bin").mkdir(parents=True)
    (env / "bin" / "python").symlink_to(outside)
    assert interpreter_inside_hub(hub, env / "bin" / "python") is False

    # A chain that detours through the outside before coming back is refused too.
    detour = hub / "shared_envs" / "detour"
    (detour / "bin").mkdir(parents=True)
    hop = tmp_path / "elsewhere" / "hop"
    hop.symlink_to(detour / "bin" / "real")
    (detour / "bin" / "real").write_text("", encoding="utf-8")
    (detour / "bin" / "python").symlink_to(hop)
    assert interpreter_inside_hub(hub, detour / "bin" / "python") is False


def test_a_symlinked_bin_directory_is_refused_everywhere_an_interpreter_would_run(
    hub, tmp_path, no_subprocess, monkeypatch
):
    from provider_hub.venv import interpreter_inside_hub

    external = _plain_env(tmp_path / "elsewhere" / "env")
    env = hub / "shared_envs" / "fp"
    env.mkdir(parents=True)
    (env / "bin").symlink_to(external / "bin", target_is_directory=True)
    (env / "pyvenv.cfg").write_text(
        f"home = /usr/bin\nversion = {sys.version_info.major}.{sys.version_info.minor}.0\n",
        encoding="utf-8",
    )
    assert interpreter_inside_hub(hub, env / "bin" / "python") is False

    # Boot reconcile neither adopts it nor probes it.
    _state_with(_row("alpha", env, []))
    summary = env_registry.reconcile_environments(
        validate=_validate, probe=_never_probe
    )
    assert summary["adopted"] == [] and load_state()["plugin_envs"] == {}

    # A recorded environment with such a bin is not reused: the install builds a new directory instead.
    manifest = _manifest("alpha", [REQ_A])
    state = load_state()
    state["plugin_envs"] = {environment_fingerprint(manifest): {"path": str(env)}}
    save_state(state)
    calls = []
    monkeypatch.setattr(venvmod.subprocess, "run", _fake_run_that_builds(calls))
    built = PluginEnvironment(hub).install(manifest)
    assert built != env
    assert not any(str(external) in " ".join(call) for call in calls)
    assert (external / "bin" / "python").exists()


def test_a_directory_link_inside_the_environment_cannot_carry_the_interpreter_outside(
    hub, tmp_path
):
    from provider_hub.venv import interpreter_inside_hub

    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "python").write_text("", encoding="utf-8")

    # env/bin/python -> env/linked/python, with env/linked -> the outside directory.
    one = hub / "shared_envs" / "one"
    (one / "bin").mkdir(parents=True)
    (one / "linked").symlink_to(outside, target_is_directory=True)
    (one / "bin" / "python").symlink_to(one / "linked" / "python")
    assert interpreter_inside_hub(hub, one / "bin" / "python") is False

    # Two levels down: env/a is a real directory, env/a/b is the link.
    two = hub / "shared_envs" / "two"
    (two / "bin").mkdir(parents=True)
    (two / "a").mkdir()
    (two / "a" / "b").symlink_to(outside, target_is_directory=True)
    (two / "bin" / "python").symlink_to(two / "a" / "b" / "python")
    assert interpreter_inside_hub(hub, two / "bin" / "python") is False

    # Even a directory link that stays inside the environment is refused: it can be repointed.
    inner = hub / "shared_envs" / "inner"
    (inner / "bin").mkdir(parents=True)
    (inner / "real").mkdir()
    (inner / "real" / "python").write_text("", encoding="utf-8")
    (inner / "alias").symlink_to(inner / "real", target_is_directory=True)
    (inner / "bin" / "python").symlink_to(inner / "alias" / "python")
    assert interpreter_inside_hub(hub, inner / "bin" / "python") is False

    # The plain layout is untouched.
    plain = _plain_env(hub / "shared_envs" / "plain")
    assert interpreter_inside_hub(hub, plain / "bin" / "python") is True


def test_a_dotdot_after_a_directory_link_cannot_make_an_outside_interpreter_look_inside(
    hub, tmp_path
):
    from provider_hub.venv import (
        interpreter_inside_hub,
        path_inside_hub,
        validated_interpreter,
    )

    outside = tmp_path / "elsewhere"
    victim = _plain_env(outside / "victim")
    (outside / "sub").mkdir()
    (hub / "shared_envs").mkdir()
    (hub / "shared_envs" / "link").symlink_to(outside / "sub", target_is_directory=True)

    # <hub>/shared_envs/link/../victim reads as <hub>/shared_envs/victim once collapsed, but the system
    # steps into link first, so it runs the outside environment.
    stored = f"{hub}/shared_envs/link/../victim"
    assert path_inside_hub(hub, stored) is False
    assert interpreter_inside_hub(hub, f"{stored}/bin/python") is False
    assert validated_interpreter(hub, f"{stored}/bin/python") is None

    # The same inside an interpreter's own symlink target.
    env = hub / "shared_envs" / "fp"
    (env / "bin").mkdir(parents=True)
    (env / "linked").symlink_to(outside / "sub", target_is_directory=True)
    (env / "bin" / "python").symlink_to("../linked/../victim/bin/python")
    assert interpreter_inside_hub(hub, env / "bin" / "python") is False
    assert (victim / "bin" / "python").exists()

    # Any `..` in a link is refused, even one that stays inside the environment.
    plain = hub / "shared_envs" / "plain"
    (plain / "bin").mkdir(parents=True)
    (plain / "real").mkdir()
    (plain / "real" / "python").write_text("", encoding="utf-8")
    (plain / "bin" / "python").symlink_to("../real/python")
    assert interpreter_inside_hub(hub, plain / "bin" / "python") is False


def test_a_stored_interpreter_with_dotdot_is_never_run_by_the_test_reconcile_or_cleanup(
    hub, tmp_path, monkeypatch, no_subprocess
):
    from provider_hub import service
    from provider_hub.registry import register_active_provider_classes
    from provider_hub.state import active_installations
    from test_provider_hub import _manifest as plugin_manifest

    outside = tmp_path / "elsewhere"
    victim = _plain_env(outside / "victim")
    (outside / "sub").mkdir()
    (hub / "shared_envs").mkdir()
    (hub / "shared_envs" / "link").symlink_to(outside / "sub", target_is_directory=True)
    stored = f"{hub}/shared_envs/link/../victim/bin/python"
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    row = {
        "provider_id": "examplehub",
        "name": "Example",
        "active_version": "1.0.0",
        "active_path": str(bundle),
        "python_path": stored,
        "state": "active",
        "pending_restart": False,
        "manifest": plugin_manifest(dependencies={"requirements": []}),
        "config": {},
        "last_error": None,
    }
    state = load_state()
    state["installations"] = {"examplehub": row}
    state["plugin_envs"] = {"fp": {"path": f"{hub}/shared_envs/link/../victim"}}
    save_state(state)

    def never(*args, **kwargs):
        raise AssertionError("an interpreter reached through .. was run")

    monkeypatch.setattr(service, "ProviderWorkerClient", never)
    result = service.test_provider_connection("examplehub")
    assert result["ok"] is False and "hub's environments" in result["message"]
    assert register_active_provider_classes(active_installations()) == []

    summary = env_registry.reconcile_environments(
        validate=_validate, probe=_never_probe
    )
    assert summary["adopted"] == [] and summary["repointed"] == []
    assert env_registry.cleanup_environments(hub) == []
    assert (victim / "bin" / "python").exists()


def _bundle_with_cache(path):
    (path / "__pycache__").mkdir(parents=True)
    (path / "__pycache__" / "provider.cpython-314.pyc").write_bytes(b"bytecode")
    return path


def test_a_bundle_path_outside_the_hubs_bundles_is_refused_and_nothing_under_it_is_touched(
    hub, tmp_path, monkeypatch
):
    from provider_hub import service
    from provider_hub.venv import validated_bundle_path
    from test_provider_hub import _manifest as plugin_manifest

    outside = _bundle_with_cache(tmp_path / "elsewhere" / "bundle")
    real = hub / "bundles" / "examplehub" / "1.0.0" / "c"
    _bundle_with_cache(real)
    # A symlinked component: bundles/examplehub points at an outside directory.
    linked_root = _bundle_with_cache(tmp_path / "linked-target" / "1.0.0" / "c")
    (hub / "bundles" / "linked").symlink_to(
        tmp_path / "linked-target", target_is_directory=True
    )
    through_link = hub / "bundles" / "linked" / "1.0.0" / "c"
    # A ``..`` that steps through a link before collapsing.
    dotdot = f"{hub}/bundles/linked/../elsewhere"

    assert validated_bundle_path(hub, real) == real
    for refused in (outside, through_link, dotdot, "", None):
        assert validated_bundle_path(hub, refused) is None

    # The cleanup that runs before every check or test leaves each refused path alone.
    for refused in (outside, through_link):
        service._remove_bundle_runtime_artifacts(refused)
    assert (outside / "__pycache__").exists() and (linked_root / "__pycache__").exists()
    service._remove_bundle_runtime_artifacts(real)
    assert not (real / "__pycache__").exists()

    # The connection test refuses to run from them, flags the installation, and removes nothing.
    env = _plain_env(hub / "envs" / "examplehub" / "1.0.0" / "fp")
    for refused in (outside, through_link):
        row = {
            "provider_id": "examplehub",
            "name": "Example",
            "active_version": "1.0.0",
            "active_path": str(refused),
            "python_path": str(env / "bin" / "python"),
            "state": "active",
            "pending_restart": False,
            "manifest": plugin_manifest(dependencies={"requirements": []}),
            "config": {},
            "last_error": None,
        }
        state = load_state()
        state["installations"] = {"examplehub": row}
        save_state(state)

        def never(*args, **kwargs):
            raise AssertionError("a worker was started for a bundle outside the hub")

        monkeypatch.setattr(service, "ProviderWorkerClient", never)
        result = service.test_provider_connection("examplehub")
        assert result["ok"] is False and "hub's bundles" in result["message"]
        assert load_state()["installations"]["examplehub"]["needs_repair"] is True
        assert (outside / "__pycache__").exists() and (
            linked_root / "__pycache__"
        ).exists()


def test_boot_flags_an_installation_whose_bundle_is_outside_the_hub_and_registers_nothing(
    hub, tmp_path, no_subprocess
):
    from provider_hub.registry import register_active_provider_classes
    from provider_hub.state import active_installations

    outside = _bundle_with_cache(tmp_path / "elsewhere" / "bundle")
    env = _legacy_env(hub, "alpha", [])
    _state_with(_row("alpha", env, [], active_path=str(outside)))

    summary = env_registry.reconcile_environments(
        validate=_validate, probe=_never_probe
    )

    assert summary["needs_repair"] == ["alpha"]
    assert load_state()["installations"]["alpha"]["needs_repair"] is True
    assert register_active_provider_classes(active_installations()) == []
    assert (outside / "__pycache__").exists()


def _fake_proc(tmp_path, pid=None):
    """A /proc with one process of ours that runs from somewhere unrelated."""
    pid = pid or str(os.getpid() + 1)
    proc = tmp_path / "proc"
    entry = proc / pid
    (entry / "fd").mkdir(parents=True)
    (entry / "exe").symlink_to("/usr/bin/true")
    (entry / "cwd").symlink_to("/")
    (entry / "maps").write_text("")
    (entry / "cmdline").write_bytes(b"true\0")
    (entry / "environ").write_bytes(b"HOME=/root\0")
    (entry / "stat").write_text(f"{pid} (true) S " + "0 " * 18 + "99999999999999 0\n")
    return proc, entry


def _venv_sleeps(monkeypatch, sleep):
    """Replace the sleep the venv module sees with ``sleep``.

    The venv module gets its own view of ``time``. Patching ``time.sleep`` itself
    would also catch every other thread in the process that sleeps, such as a
    worker-release poll left running by an earlier test, and make it spin.
    """

    class VenvClock:
        def __getattr__(self, name):
            return getattr(time, name)

    VenvClock.sleep = staticmethod(sleep)
    monkeypatch.setattr(venvmod, "time", VenvClock())


def _unreadable_reads(monkeypatch, entry, failures):
    """Make the first ``failures`` reads of the fake process's exe link raise PermissionError."""
    real_readlink = venvmod.os.readlink
    seen = {"count": 0, "sleeps": []}

    def readlink(path, *args, **kwargs):
        if str(path) == str(entry / "exe"):
            seen["count"] += 1
            if seen["count"] <= failures:
                raise PermissionError(13, "Permission denied")
        return real_readlink(path, *args, **kwargs)

    monkeypatch.setattr(venvmod.os, "readlink", readlink)
    _venv_sleeps(monkeypatch, seen["sleeps"].append)
    return seen


def test_a_process_unreadable_once_and_then_readable_does_not_block_cleanup(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    seen = _unreadable_reads(monkeypatch, entry, failures=1)

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is False
    assert seen["count"] == 2


def test_a_process_unreadable_once_and_then_gone_does_not_block_cleanup(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    real_readlink = venvmod.os.readlink
    seen = {"count": 0}

    def readlink(path, *args, **kwargs):
        if str(path) == str(entry / "exe"):
            seen["count"] += 1
            if seen["count"] == 1:
                raise PermissionError(13, "Permission denied")
            shutil.rmtree(entry)
            raise FileNotFoundError(2, "No such file or directory")
        return real_readlink(path, *args, **kwargs)

    monkeypatch.setattr(venvmod.os, "readlink", readlink)
    _venv_sleeps(monkeypatch, lambda _seconds: None)

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is False
    assert not entry.exists()


def test_a_process_unreadable_once_and_then_exited_with_a_lookup_error_does_not_block_cleanup(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    real_readlink = venvmod.os.readlink
    seen = {"count": 0}

    def readlink(path, *args, **kwargs):
        if str(path) == str(entry / "exe"):
            seen["count"] += 1
            if seen["count"] == 1:
                raise PermissionError(13, "Permission denied")
            shutil.rmtree(entry)
            raise ProcessLookupError(3, "No such process")
        return real_readlink(path, *args, **kwargs)

    monkeypatch.setattr(venvmod.os, "readlink", readlink)
    _venv_sleeps(monkeypatch, lambda _seconds: None)

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is False
    assert not entry.exists()


def test_a_lookup_error_for_a_pid_whose_entry_is_still_there_still_blocks_cleanup(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    real_readlink = venvmod.os.readlink
    seen = {"count": 0}

    def readlink(path, *args, **kwargs):
        if str(path) == str(entry / "exe"):
            seen["count"] += 1
            raise (
                PermissionError(13, "Permission denied")
                if seen["count"] == 1
                else ProcessLookupError(3, "No such process")
            )
        return real_readlink(path, *args, **kwargs)

    monkeypatch.setattr(venvmod.os, "readlink", readlink)
    _venv_sleeps(monkeypatch, lambda _seconds: None)

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is True


def test_an_io_error_on_a_descriptor_after_a_denied_first_look_keeps_the_process_in_use(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    (entry / "fd" / "7").symlink_to("/anywhere")
    real_readlink = venvmod.os.readlink
    seen = {"count": 0}

    def readlink(path, *args, **kwargs):
        if str(path) == str(entry / "exe"):
            seen["count"] += 1
            if seen["count"] == 1:
                raise PermissionError(13, "Permission denied")
        if str(path) == str(entry / "fd" / "7"):
            raise OSError(5, "Input/output error")
        return real_readlink(path, *args, **kwargs)

    monkeypatch.setattr(venvmod.os, "readlink", readlink)
    _venv_sleeps(monkeypatch, lambda _seconds: None)

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is True


def test_a_process_unreadable_once_and_then_failing_for_another_reason_still_blocks_cleanup(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    real_readlink = venvmod.os.readlink
    seen = {"count": 0}

    def readlink(path, *args, **kwargs):
        if str(path) == str(entry / "exe"):
            seen["count"] += 1
            raise (
                PermissionError(13, "Permission denied")
                if seen["count"] == 1
                else OSError(24, "Too many open files")
            )
        return real_readlink(path, *args, **kwargs)

    monkeypatch.setattr(venvmod.os, "readlink", readlink)
    _venv_sleeps(monkeypatch, lambda _seconds: None)

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is True


def test_a_missing_file_in_a_process_that_is_still_there_still_blocks_cleanup(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    real_readlink = venvmod.os.readlink
    seen = {"count": 0}

    def readlink(path, *args, **kwargs):
        if str(path) == str(entry / "exe"):
            seen["count"] += 1
            raise (
                PermissionError(13, "Permission denied")
                if seen["count"] == 1
                else FileNotFoundError(2, "No such file")
            )
        return real_readlink(path, *args, **kwargs)

    monkeypatch.setattr(venvmod.os, "readlink", readlink)
    _venv_sleeps(monkeypatch, lambda _seconds: None)

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is True


def test_a_process_that_turns_readable_and_uses_the_directory_still_blocks_cleanup(
    tmp_path, monkeypatch
):
    env = tmp_path / "env"
    env.mkdir()
    proc, entry = _fake_proc(tmp_path)
    (entry / "cwd").unlink()
    (entry / "cwd").symlink_to(env)
    _unreadable_reads(monkeypatch, entry, failures=1)

    assert venvmod.processes_using_directory(env, proc=str(proc)) is True


def test_a_denied_descriptor_is_unresolved_on_the_retry_and_keeps_the_process_in_use(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    (entry / "fd" / "7").symlink_to("/anywhere")
    real_readlink = venvmod.os.readlink
    seen = {"count": 0}

    def readlink(path, *args, **kwargs):
        if str(path) == str(entry / "exe"):
            seen["count"] += 1
            if seen["count"] == 1:
                raise PermissionError(13, "Permission denied")
        if str(path) == str(entry / "fd" / "7"):
            raise PermissionError(13, "Permission denied")
        return real_readlink(path, *args, **kwargs)

    monkeypatch.setattr(venvmod.os, "readlink", readlink)
    _venv_sleeps(monkeypatch, lambda _seconds: None)

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is True


def test_a_descriptor_denied_on_the_first_look_is_retried_and_dropped_once_readable(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    (entry / "fd" / "7").symlink_to("/anywhere")
    real_readlink = venvmod.os.readlink
    seen = {"count": 0}

    def readlink(path, *args, **kwargs):
        if str(path) == str(entry / "fd" / "7"):
            seen["count"] += 1
            if seen["count"] == 1:
                raise PermissionError(13, "Permission denied")
        return real_readlink(path, *args, **kwargs)

    monkeypatch.setattr(venvmod.os, "readlink", readlink)
    _venv_sleeps(monkeypatch, lambda _seconds: None)

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is False
    assert seen["count"] == 2


def test_a_process_whose_entry_cannot_be_checked_after_a_missing_file_still_blocks_cleanup(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    real_readlink = venvmod.os.readlink
    real_lstat = venvmod.os.lstat
    seen = {"count": 0}

    def readlink(path, *args, **kwargs):
        if str(path) == str(entry / "exe"):
            seen["count"] += 1
            raise (
                PermissionError(13, "Permission denied")
                if seen["count"] == 1
                else FileNotFoundError(2, "No such file")
            )
        return real_readlink(path, *args, **kwargs)

    def lstat(path, *args, **kwargs):
        if str(path) == str(entry):
            raise PermissionError(13, "Permission denied")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(venvmod.os, "readlink", readlink)
    monkeypatch.setattr(venvmod.os, "lstat", lstat)
    _venv_sleeps(monkeypatch, lambda _seconds: None)

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is True


def _failing_exe(monkeypatch, entry, errors):
    """The exe link of the fake process raises the given errors in turn, then reads normally.

    Returns a counter of all reads of that link.
    """
    real_readlink = venvmod.os.readlink
    queue = list(errors)
    reads = {"count": 0}

    def readlink(path, *args, **kwargs):
        if str(path) == str(entry / "exe"):
            reads["count"] += 1
            if queue:
                raise queue.pop(0)
        return real_readlink(path, *args, **kwargs)

    monkeypatch.setattr(venvmod.os, "readlink", readlink)
    _venv_sleeps(monkeypatch, lambda _seconds: None)
    return reads


def test_an_io_error_on_the_first_look_is_retried_and_dropped_once_readable(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    reads = _failing_exe(monkeypatch, entry, [OSError(5, "Input/output error")])

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is False
    assert reads["count"] == 2


def test_an_io_error_that_persists_keeps_the_process_in_use(tmp_path, monkeypatch):
    proc, entry = _fake_proc(tmp_path)
    _failing_exe(monkeypatch, entry, [OSError(5, "Input/output error")] * 10)

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is True


def test_a_missing_file_on_the_first_look_in_a_live_process_keeps_it_in_use(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    _failing_exe(monkeypatch, entry, [FileNotFoundError(2, "No such file")] * 10)

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is True


def test_a_process_whose_entry_vanished_on_the_first_look_is_dropped(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    real_readlink = venvmod.os.readlink

    def readlink(path, *args, **kwargs):
        if str(path) == str(entry / "exe"):
            shutil.rmtree(entry)
            raise FileNotFoundError(2, "No such file")
        return real_readlink(path, *args, **kwargs)

    monkeypatch.setattr(venvmod.os, "readlink", readlink)
    _venv_sleeps(monkeypatch, lambda _seconds: None)

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is False


def test_an_unreadable_process_that_began_before_this_one_is_not_counted(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    mine = proc / str(os.getpid())
    mine.mkdir()
    (mine / "stat").write_text(
        f"{os.getpid()} (pytest) S " + "0 " * 18 + "99999999999999999 0\n"
    )
    _failing_exe(monkeypatch, entry, [OSError(5, "Input/output error")] * 10)
    (entry / "stat").write_text(f"{entry.name} (old) S " + "0 " * 18 + "1 0\n")

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is False


def _zombie(entry, threads=()):
    """Make the fake process a zombie leader, with the given other thread ids still listed."""
    (entry / "stat").write_text(
        f"{entry.name} (true) Z " + "0 " * 18 + "99999999999999 0\n"
    )
    for tid in (entry.name, *threads):
        (entry / "task" / tid).mkdir(parents=True)


def test_a_fully_exited_zombie_does_not_block_cleanup(tmp_path, monkeypatch):
    proc, entry = _fake_proc(tmp_path)
    _zombie(entry)
    reads = _failing_exe(
        monkeypatch, entry, [FileNotFoundError(2, "No such file")] * 10
    )

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is False
    assert reads["count"] == 1


def test_a_zombie_leader_with_a_live_thread_still_blocks_cleanup(tmp_path, monkeypatch):
    proc, entry = _fake_proc(tmp_path)
    _zombie(entry, threads=(str(os.getpid() + 2),))
    _failing_exe(monkeypatch, entry, [FileNotFoundError(2, "No such file")] * 10)

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is True


def test_a_zombie_replaced_by_a_live_process_between_the_reads_keeps_the_pid_in_use(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    _zombie(entry)
    real_listdir = venvmod.os.listdir

    def listdir(path, *args, **kwargs):
        listed = real_listdir(path, *args, **kwargs)
        if str(path) == str(entry / "task"):
            # reaped, and the pid taken by a live single-threaded process
            (entry / "stat").write_text(
                f"{entry.name} (python) S " + "0 " * 18 + "88888888888888 0\n"
            )
        return listed

    monkeypatch.setattr(venvmod.os, "listdir", listdir)
    _failing_exe(monkeypatch, entry, [FileNotFoundError(2, "No such file")] * 10)

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is True


def test_a_pid_reused_again_and_again_by_other_zombies_keeps_the_pid_in_use(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    _zombie(entry)
    real_listdir = venvmod.os.listdir
    looks = {"count": 0}

    def listdir(path, *args, **kwargs):
        listed = real_listdir(path, *args, **kwargs)
        if str(path) == str(entry / "task"):
            looks["count"] += (
                1  # a different zombie holds the pid after every task listing
            )
            (entry / "stat").write_text(
                f"{entry.name} (true) Z "
                + "0 " * 18
                + f"{88888888888888 + looks['count']} 0\n"
            )
        return listed

    monkeypatch.setattr(venvmod.os, "listdir", listdir)
    _failing_exe(monkeypatch, entry, [FileNotFoundError(2, "No such file")] * 10)

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is True


def test_a_failed_state_read_keeps_the_process_in_use(tmp_path, monkeypatch):
    proc, entry = _fake_proc(tmp_path)
    _zombie(entry)
    (entry / "stat").unlink()
    (entry / "stat").mkdir()
    _failing_exe(monkeypatch, entry, [FileNotFoundError(2, "No such file")] * 10)

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is True


def _failing_entry_stat(monkeypatch, entry, error=None, uid=None):
    """os.stat of the fake process entry raises ``error``, or reports another owner ``uid``."""
    real_stat = venvmod.os.stat

    def stat(path, *args, **kwargs):
        if str(path) == str(entry):
            if error is not None:
                raise error
            return SimpleNamespace(st_uid=uid)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(venvmod.os, "stat", stat)


def test_a_failed_ownership_lookup_on_a_live_unreadable_process_keeps_it_in_use(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    _failing_entry_stat(monkeypatch, entry, error=OSError(5, "Input/output error"))
    _failing_exe(monkeypatch, entry, [PermissionError(13, "Permission denied")] * 10)

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is True


def test_a_failed_ownership_lookup_on_a_process_that_reads_clean_does_not_block_cleanup(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    _failing_entry_stat(monkeypatch, entry, error=OSError(5, "Input/output error"))

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is False


def test_a_first_entry_permission_error_is_retried_and_still_blocks_if_unreadable(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    _failing_entry_stat(
        monkeypatch, entry, error=PermissionError(13, "Permission denied")
    )
    _failing_exe(monkeypatch, entry, [PermissionError(13, "Permission denied")] * 10)

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is True


def test_a_first_entry_permission_error_on_a_process_that_then_reads_clean_is_dropped(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    _failing_entry_stat(
        monkeypatch, entry, error=PermissionError(13, "Permission denied")
    )
    reads = _failing_exe(monkeypatch, entry, [PermissionError(13, "Permission denied")])

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is False
    assert reads["count"] == 2


def test_an_unreadable_process_confirmed_to_belong_to_someone_else_is_not_counted(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    _failing_entry_stat(monkeypatch, entry, uid=os.getuid() + 1)
    _failing_exe(monkeypatch, entry, [PermissionError(13, "Permission denied")] * 10)

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is False


def test_an_unreadable_start_time_counts_the_process_as_possibly_newer(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    mine = proc / str(os.getpid())
    mine.mkdir()
    (mine / "stat").write_text(f"{os.getpid()} (pytest) S " + "0 " * 18 + "100 0\n")
    (entry / "stat").unlink()
    (entry / "stat").mkdir()  # reading it fails
    _failing_exe(monkeypatch, entry, [PermissionError(13, "Permission denied")] * 10)

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is True


def _stat_line(pid, comm="true", state="S", flags=0, start=99999999999999):
    after = [state, "1", "1", "1", "0", "-1", str(flags), *["0"] * 12, str(start), "0"]
    return f"{pid} ({comm}) {' '.join(after)}\n"


def test_a_newer_kernel_thread_does_not_block_cleanup(tmp_path, monkeypatch):
    proc, entry = _fake_proc(tmp_path)
    (entry / "stat").write_text(
        _stat_line(entry.name, comm="kworker/0:1", flags=0x00200040)
    )
    reads = _failing_exe(
        monkeypatch, entry, [FileNotFoundError(2, "No such file")] * 10
    )

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is False
    assert reads["count"] == 1


def test_an_unreadable_stat_with_a_missing_exe_still_blocks_cleanup(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    (entry / "stat").unlink()
    (entry / "stat").mkdir()
    _failing_exe(monkeypatch, entry, [FileNotFoundError(2, "No such file")] * 10)

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is True


def test_a_command_name_with_parentheses_does_not_confuse_the_flags(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    tricky = "x) S 1 1 1 0 -1 2097152 0 (y"
    _failing_exe(monkeypatch, entry, [FileNotFoundError(2, "No such file")] * 20)

    # the name looks like it carries the kernel thread flag, the real flags say it does not
    (entry / "stat").write_text(_stat_line(entry.name, comm=tricky, flags=0))
    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is True

    # the name looks harmless, the real flags say kernel thread
    (entry / "stat").write_text(_stat_line(entry.name, comm=tricky, flags=0x00200000))
    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is False


@pytest.mark.parametrize(
    "error",
    [FileNotFoundError(2, "No such file"), NotADirectoryError(20, "Not a directory")],
)
def test_no_proc_at_all_leaves_the_decision_to_the_other_safeguards(
    tmp_path, monkeypatch, error
):
    def refuse(_proc):
        raise error

    monkeypatch.setattr(venvmod, "_candidate_pids", refuse)

    assert venvmod.processes_using_directory(tmp_path / "env") is None


@pytest.mark.parametrize(
    "error",
    [
        OSError(24, "Too many open files"),
        OSError(12, "Out of memory"),
        PermissionError(13, "denied"),
    ],
)
def test_a_proc_that_cannot_be_listed_right_now_counts_as_in_use(
    tmp_path, monkeypatch, error
):
    def refuse(_proc):
        raise error

    monkeypatch.setattr(venvmod, "_candidate_pids", refuse)

    assert venvmod.processes_using_directory(tmp_path / "env") is True


def test_a_process_that_stayed_unreadable_is_not_waited_for_again_in_the_same_pass(
    tmp_path, monkeypatch
):
    proc, entry = _fake_proc(tmp_path)
    seen = _unreadable_reads(monkeypatch, entry, failures=10**6)
    stuck = set()

    assert (
        venvmod.processes_using_directory(tmp_path / "one", proc=str(proc), stuck=stuck)
        is True
    )
    assert len(seen["sleeps"]) == venvmod._UNREADABLE_RETRIES and len(stuck) == 1
    assert (
        venvmod.processes_using_directory(tmp_path / "two", proc=str(proc), stuck=stuck)
        is True
    )
    assert len(seen["sleeps"]) == venvmod._UNREADABLE_RETRIES  # no new wait

    # A fresh pass starts from nothing and looks again.
    assert (
        venvmod.processes_using_directory(
            tmp_path / "three", proc=str(proc), stuck=set()
        )
        is True
    )
    assert len(seen["sleeps"]) == 2 * venvmod._UNREADABLE_RETRIES


def test_a_stuck_pid_that_became_readable_is_judged_afresh(tmp_path, monkeypatch):
    proc, entry = _fake_proc(tmp_path)
    _unreadable_reads(monkeypatch, entry, failures=0)
    stuck = {(entry.name, 99999999999999)}

    assert (
        venvmod.processes_using_directory(tmp_path / "env", proc=str(proc), stuck=stuck)
        is False
    )


def test_a_cleanup_pass_shares_one_stuck_set_and_the_next_pass_starts_over(
    hub, monkeypatch
):
    seen = []

    def scan(directory, proc="/proc", stuck=None):
        seen.append(stuck)
        return False

    monkeypatch.setattr(env_registry, "processes_using_directory", scan)
    save_state(load_state())
    _legacy_env(hub, "alpha", [])
    _legacy_env(hub, "beta", [])

    assert len(env_registry.cleanup_environments(hub)) == 2
    assert len(seen) == 2 and seen[0] is not None and seen[0] is seen[1]
    _legacy_env(hub, "gamma", [])
    _legacy_env(hub, "delta", [])
    env_registry.cleanup_environments(hub)
    assert seen[2] is seen[3] and seen[2] is not seen[0]


def test_a_process_that_stays_unreadable_still_blocks_cleanup(tmp_path, monkeypatch):
    proc, entry = _fake_proc(tmp_path)
    seen = _unreadable_reads(monkeypatch, entry, failures=10**6)

    assert venvmod.processes_using_directory(tmp_path / "env", proc=str(proc)) is True
    assert seen["count"] == 1 + venvmod._UNREADABLE_RETRIES
    assert seen["sleeps"] == [venvmod._UNREADABLE_PAUSE] * venvmod._UNREADABLE_RETRIES


_NON_DUMPABLE = (
    "import ctypes, os, pathlib, sys, time\n"
    "ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)\n"  # PR_SET_DUMPABLE: its /proc files are unreadable to others
    "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()))\n"
    "time.sleep(60)\n"
)


def _wait_for_pid(path):
    deadline = time.monotonic() + 20
    while True:
        text = path.read_text() if path.exists() else ""
        if text.isdigit():
            return int(text)
        assert time.monotonic() < deadline, "the helper process did not start"
        time.sleep(0.05)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs /proc")
def test_the_real_scan_still_counts_an_unreadable_descendant_of_the_test_run(tmp_path):
    ready = tmp_path / "ready"
    child = subprocess.Popen([sys.executable, "-c", _NON_DUMPABLE, str(ready)])
    try:
        pid = _wait_for_pid(ready)
        # The entry of a non-dumpable process of ours stays ours, but its files
        # are unreadable to a runner without ptrace rights (root, or one with
        # CAP_SYS_PTRACE, can read them, and then there is nothing to count).
        try:
            os.readlink(f"/proc/{pid}/exe")
        except PermissionError:
            pass
        else:
            pytest.skip("this runner can read the files of a non-dumpable process")
        if os.stat(f"/proc/{pid}").st_uid != os.getuid():
            pytest.skip(
                "the entry of a non-dumpable process is not owned by the runner here"
            )
        assert venvmod.processes_using_directory(tmp_path / "env") is True
    finally:
        child.kill()
        child.wait()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs /proc")
def test_an_unreadable_process_of_someone_elses_session_is_not_a_candidate(tmp_path):
    ready = tmp_path / "ready"
    # Started through a shell that exits at once, so nothing of ours is its parent.
    subprocess.run(
        [
            "sh",
            "-c",
            '"$0" -c "$1" "$2" >/dev/null 2>&1 &',
            sys.executable,
            _NON_DUMPABLE,
            str(ready),
        ],
        check=True,
    )
    stray = _wait_for_pid(ready)
    try:
        with open(f"/proc/{stray}/stat", encoding="utf-8", errors="replace") as handle:
            parent = int(handle.read().rsplit(")", 1)[1].split()[1])
        if parent == os.getpid():
            pytest.skip("the helper was not reparented away from the test run here")
        assert str(stray) not in venvmod._candidate_pids("/proc")
        assert venvmod.processes_using_directory(tmp_path / "env") is False
    finally:
        try:
            os.kill(stray, 9)  # not our child, so there is nothing to reap
        except ProcessLookupError:
            pass


def test_boot_reconcile_never_points_a_row_at_an_environment_a_cleanup_is_deleting(
    hub, no_subprocess, monkeypatch
):
    """The cleanup commits its plan, reconcile tries to write a reference, then the deletion runs."""
    import threading

    first = _legacy_env(hub, "alpha", [REQ_A], old_fp="fp1")
    second = _legacy_env(hub, "beta_plugin", [REQ_A], old_fp="fp2")
    fingerprint = environment_fingerprint(_manifest("alpha", [REQ_A]))
    # The shared environment is recorded and nothing references it any more; one row runs from its own.
    state = load_state()
    state["installations"] = {"beta_plugin": _row("beta_plugin", second, [REQ_A])}
    state["plugin_envs"] = {fingerprint: {"path": str(first)}}
    save_state(state)

    probing = threading.Event()
    go_on = threading.Event()
    deleting = threading.Event()
    go_delete = threading.Event()
    real_rmtree = env_registry.shutil.rmtree

    def probe(manifest, bundle, python):
        probing.set()
        assert go_on.wait(60)

    def slow_rmtree(path, *args, **kwargs):
        deleting.set()
        assert go_delete.wait(60)
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(env_registry.shutil, "rmtree", slow_rmtree)
    summaries = []
    reconciler = threading.Thread(
        target=lambda: summaries.append(
            env_registry.reconcile_environments(validate=_validate, probe=probe)
        )
    )
    reconciler.start()
    assert probing.wait(60)
    cleaner = threading.Thread(target=lambda: env_registry.cleanup_environments(hub))
    cleaner.start()
    assert deleting.wait(60)
    go_on.set()  # reconcile now tries to repoint the row at the environment being deleted
    reconciler.join(1.0)
    assert reconciler.is_alive()  # it waits for the cleanup to finish
    go_delete.set()
    cleaner.join(60)
    reconciler.join(60)

    assert not first.exists()
    row = load_state()["installations"]["beta_plugin"]
    assert row["python_path"] == str(second / "bin" / "python")
    assert Path(row["python_path"]).exists()
    assert summaries == [
        {"adopted": [], "repointed": [], "needs_repair": [], "kept": []}
    ]
