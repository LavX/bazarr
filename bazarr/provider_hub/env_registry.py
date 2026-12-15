# coding=utf-8
"""Which environment each dependency set runs in, and what happens to the old ones.

``state.json`` keeps one record, ``plugin_envs``, that maps an environment
fingerprint (see ``venv.environment_fingerprint``) to the directory of the venv
built for it. Installations point at an environment through ``python_path`` and
``staged_python_path``; nothing is counted, an environment is referenced when
some installation row names its interpreter.

Two entry points, both free of pip and of the network:

* ``reconcile_environments`` runs at boot. It records the environments that
  installations already use, in place, and marks an active installation whose
  environment is gone as ``needs_repair``. It never builds anything.
* ``cleanup_environments`` runs outside boot, from the scheduled update check.
  It removes recorded environments that nothing references, and the old
  per-provider environments nothing references any more.
"""

from __future__ import annotations

import contextlib
import logging
import os
import platform
import shutil
import stat
import sys

from collections.abc import Callable
from pathlib import Path
from typing import Any

from .datadir import SnapshotRefused
from .state import (
    corrupt_copies,
    process_lock,
    provider_hub_dir,
    load_state,
    load_state_strict,
    mutate_state,
    mutate_state_checked,
    read_state_document,
)
from .state_store import StateConflictError
from .venv import (
    SHARED_ENV_DIR,
    _ENV_LOCK,
    environment_fingerprint,
    has_parent_reference,
    is_pinned,
    path_key,
    pinned_paths,
    processes_using_directory,
    python_executable,
    validated_bundle_path,
    validated_hub_path,
    validated_interpreter,
)

logger = logging.getLogger(__name__)

ENV_REGISTRY_KEY = "plugin_envs"
NEEDS_REPAIR_MESSAGE = "The plugin's Python environment is missing or broken. Repair it to rebuild the environment."

# ELF e_machine values by platform.machine(), to tell an environment built for
# another architecture from one that runs here.
_ELF_MACHINES = {
    "x86_64": 62,
    "amd64": 62,
    "aarch64": 183,
    "arm64": 183,
    "armv7l": 40,
    "armv8l": 40,
    "i686": 3,
    "i386": 3,
    "ppc64le": 21,
    "s390x": 22,
    "riscv64": 243,
}


def registry(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    envs = state.get(ENV_REGISTRY_KEY)
    if not isinstance(envs, dict):
        envs = {}
        state[ENV_REGISTRY_KEY] = envs
    return envs


def register_environment(
    state: dict[str, Any], fingerprint: str, env_path: str | Path
) -> None:
    """Record ``env_path`` as the environment for ``fingerprint``.

    The environment that just passed the worker check replaces whatever was
    recorded: the install only builds a different directory when the recorded
    one could not be used. The replaced directory stays until nothing
    references it and a cleanup removes it.
    """
    registry(state)[fingerprint] = {"path": str(env_path)}


def env_dir_of(python_path: str | Path) -> str:
    """The venv directory an interpreter path belongs to."""
    return path_key(Path(python_path).parent.parent)


def referenced_env_paths(state: dict[str, Any]) -> set[str]:
    referenced: set[str] = set()
    for row in (state.get("installations") or {}).values():
        if not isinstance(row, dict):
            continue
        for key in ("python_path", "staged_python_path"):
            if row.get(key):
                referenced.add(env_dir_of(row[key]))
    # The previous release of each plugin is kept so it can be gone back to, and a release that is still draining
    # runs: their environments are in use as much as the active ones are.
    for release in getattr(state, "retained_releases", ()):
        if release.get("python_path"):
            referenced.add(env_dir_of(release["python_path"]))
    return referenced


def protected_env_paths(state: dict[str, Any]) -> set[str]:
    """Environments a stopped install must not remove: referenced or recorded ones."""
    recorded = {
        path_key(entry["path"])
        for entry in registry(state).values()
        if isinstance(entry, dict) and isinstance(entry.get("path"), str)
    }
    return referenced_env_paths(state) | recorded


def _interpreter_matches(env_dir: Path) -> bool:
    """Whether the venv was made by the running interpreter's minor version."""
    try:
        text = (env_dir / "pyvenv.cfg").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key.strip() in ("version", "version_info"):
            parts = value.strip().split(".")
            return parts[:2] == [
                str(sys.version_info.major),
                str(sys.version_info.minor),
            ]
    return False


def _machine_matches(env_dir: Path) -> bool:
    """Whether the venv's interpreter is built for this machine's architecture.

    Read from the ELF header of the interpreter the venv links to. A file that
    is not ELF, or a machine this table does not know, is not judged.
    """
    expected = _ELF_MACHINES.get(platform.machine().lower())
    if expected is None:
        return True
    try:
        with open(python_executable(env_dir).resolve(), "rb") as handle:
            head = handle.read(20)
    except OSError:
        return False
    if head[:4] != b"\x7fELF" or len(head) < 20:
        return True
    return int.from_bytes(head[18:20], "big" if head[5] == 2 else "little") == expected


def _requirements_match(env_dir: Path, manifest) -> bool:
    """Whether the environment was built for exactly this dependency set.

    An environment with no dependencies has no ``requirements.txt`` to read, so
    a missing file only matches the empty set; a file that is there is compared
    either way, so an environment with packages is never adopted as an empty one.
    """
    wanted = {requirement.pip_line for requirement in manifest.dependency_requirements}
    try:
        lines = (env_dir / "requirements.txt").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return not wanted
    except (OSError, UnicodeError):
        return False
    return {line.strip() for line in lines if line.strip()} == wanted


def _adoptable(env_dir: Path, manifest) -> bool:
    return (
        _interpreter_matches(env_dir)
        and _machine_matches(env_dir)
        and _requirements_match(env_dir, manifest)
    )


def _recorded_dir(envs: dict[str, Any], fingerprint: str, root: Path) -> Path | None:
    """The recorded environment for a dependency set, only if it is the hub's own and has an interpreter."""
    entry = envs.get(fingerprint)
    if isinstance(entry, dict) and isinstance(entry.get("path"), str):
        recorded = validated_hub_path(root, entry["path"])
        if recorded is not None and python_executable(recorded).exists():
            interpreter = validated_interpreter(root, python_executable(recorded))
            if interpreter is not None:
                return interpreter.parent.parent
    return None


def reconcile_environments(
    *,
    validate: Callable[[dict[str, Any], bool], Any],
    probe: Callable[[Any, Path, Path], None] | None = None,
    probe_data: Callable[[Any, Path, Path, dict[str, Any], bool], None] | None = None,
    root: str | Path | None = None,
    verify_bundle: Callable[[Any, Path], None] | None = None,
) -> dict[str, list[str]]:
    """Adopt the environments installations already use. Boot-safe: no pip, no network.

    ``validate(row, staged)`` returns the row's validated manifest (the staged one
    when ``staged``). ``probe(manifest, bundle_path, python_path)`` is the worker
    import check and raises when the interpreter cannot run the plugin.
    ``probe_data`` also gets the row and slot for a release-data-aware check.

    * An environment on disk that matches the installation's dependency set is
      recorded where it is. It is not moved, copied or rebuilt.
    * A second installation with the same dependency set is pointed at the
      recorded environment, but only once the probe passes there. When it fails,
      the installation keeps the environment it had.
    * An installation whose release is revoked, or held back, is not probed and keeps the environment it has.
    * An active installation whose interpreter is gone is marked ``needs_repair``
      and gets the error text installation errors use.
    * An active installation already flagged is looked at again, switched on or off, and its flag goes when
      the static checks pass: the interpreter is there and fits this host, and the bundle matches its
      manifest. No worker is started to prove it, so a fault only a worker would show is not this check's.
      Only the repair message goes with the flag; any other error stays.

    The probes run without the state lock; the result is applied in one write
    that skips any row that changed in the meantime.
    """
    if probe is None and probe_data is None:
        raise TypeError("An environment probe is required")
    summary: dict[str, list[str]] = {
        "adopted": [],
        "repointed": [],
        "needs_repair": [],
        "kept": [],
    }
    root = Path(root) if root is not None else provider_hub_dir()
    try:
        state = load_state_strict()
    except (OSError, ValueError):
        # An unreadable document is not an empty inventory: reading it as one
        # would record nothing and then write the default over what is stored.
        logger.warning(
            "Provider Hub: the state could not be read, so no environment was reconciled",
            exc_info=True,
        )
        return summary
    envs = {
        fp: dict(entry)
        for fp, entry in registry(state).items()
        if isinstance(entry, dict)
    }
    adoptions: dict[str, str] = {}
    adopted_by: dict[str, list[str]] = {}
    flags: list[str] = []
    unflags: dict[str, dict[str, Any]] = {}
    repoints: list[tuple[str, str, dict[str, Any], str]] = []
    seed_checks: dict[str, tuple[str, str, bool]] = {}

    for provider_id, row in (state.get("installations") or {}).items():
        if not isinstance(row, dict):
            continue
        for staged in (False, True):
            python_key = "staged_python_path" if staged else "python_path"
            if staged and not row.get(python_key):
                continue
            if not staged and not row.get("active_version"):
                continue
            python_path = row.get(python_key)
            if not python_path or not Path(python_path).exists():
                if not staged:
                    flags.append(provider_id)
                    summary["needs_repair"].append(provider_id)
                continue
            bundle_key = "staged_path" if staged else "active_path"
            bundle_path = row.get(bundle_key)
            if validated_bundle_path(root, bundle_path) is None:
                if staged:
                    # Activation checks the staged runtime before making it active.
                    continue
                if not isinstance(bundle_path, str):
                    flags.append(provider_id)
                    summary["needs_repair"].append(provider_id)
                    continue
                from .releases import ACTIVE_SIGNED_SEED
                from .seed import resolve_paths

                raw = row.get("manifest")
                valid = (
                    isinstance(raw, dict)
                    and resolve_paths(
                        root,
                        raw,
                        bundle_path,
                        python_path,
                        require_signed=row.get(ACTIVE_SIGNED_SEED) is True,
                    )
                    is not None
                )
                seed_checks[provider_id] = (bundle_path, python_path, valid)
                if not valid:
                    summary["needs_repair"].append(provider_id)
                continue
            # Any active row flagged as needing repair is looked at again, whatever its error says (or whether
            # it has one) and whether it is switched on: the flag goes once its environment is back.
            clearing = not staged and bool(row.get("needs_repair"))
            try:
                manifest = validate(row, staged)
            except Exception:
                continue
            fingerprint = environment_fingerprint(manifest)
            interpreter = validated_interpreter(root, python_path)
            if interpreter is None:
                # An interpreter outside the hub's own environments, or reached
                # through a symlink, is neither adopted nor probed nor pointed at.
                logger.warning(
                    "Provider Hub: %s runs from %s, which is not one of the hub's environments; left as it is",
                    provider_id,
                    python_path,
                )
                continue
            env_dir = Path(env_dir_of(interpreter))
            if clearing:
                # The flag goes only when the environment is back, its interpreter
                # is one this host can run, and the bundle still matches its
                # manifest; any failed check keeps (or sets) it.
                if not (_interpreter_matches(env_dir) and _machine_matches(env_dir)):
                    logger.warning(
                        "Provider Hub: the restored environment of %s was built for another Python or architecture",
                        provider_id,
                    )
                    continue
                bundle_for_flag = validated_bundle_path(root, row.get("active_path"))
                if verify_bundle is not None and bundle_for_flag is not None:
                    try:
                        verify_bundle(manifest, bundle_for_flag)
                    except Exception:
                        logger.warning(
                            "Provider Hub: the bundle of %s does not match its manifest",
                            provider_id,
                            exc_info=True,
                        )
                        flags.append(provider_id)
                        summary["needs_repair"].append(provider_id)
                        continue
                unflags[provider_id] = row
            recorded = _recorded_dir(envs, fingerprint, root)
            if recorded is None:
                if _adoptable(env_dir, manifest):
                    envs[fingerprint] = {"path": str(env_dir)}
                    adoptions[fingerprint] = str(env_dir)
                    summary["adopted"].append(provider_id)
                    adopted_by.setdefault(fingerprint, []).append(provider_id)
                continue
            if (
                path_key(recorded) == str(env_dir)
                or staged
                or not row.get("active_path")
            ):
                continue
            if row.get("revoked") or row.get("blocked"):
                # A release the catalog revoked, or one held back, is not run: the probe imports the plugin in a
                # worker, so it would run the code this boot exists to stop. It keeps the environment it has.
                logger.info(
                    "Provider Hub: %s is revoked or held back, so its environment is not probed",
                    provider_id,
                )
                continue
            shared_python = python_executable(recorded)
            bundle = validated_bundle_path(root, row["active_path"])
            if bundle is None:
                continue
            if verify_bundle is not None:
                try:
                    verify_bundle(manifest, bundle)
                except Exception:
                    # Modified code is not run for the probe; the installation is flagged, nothing else changes.
                    logger.warning(
                        "Provider Hub: the bundle of %s does not match its manifest",
                        provider_id,
                        exc_info=True,
                    )
                    flags.append(provider_id)
                    summary["needs_repair"].append(provider_id)
                    continue
            try:
                if probe_data is not None:
                    probe_data(manifest, bundle, shared_python, row, staged)
                elif probe is not None:
                    probe(manifest, bundle, shared_python)
            except SnapshotRefused as refusal:
                unflags.pop(provider_id, None)
                logger.info(
                    "Provider Hub: deferred %s's shared environment check: %s",
                    provider_id,
                    refusal,
                )
                summary["kept"].append(provider_id)
                continue
            except Exception as error:
                logger.warning(
                    "Provider Hub: %s stays on its own environment, the shared one failed the check: %s",
                    provider_id,
                    error,
                )
                summary["kept"].append(provider_id)
                continue
            repoints.append((provider_id, python_key, row, str(shared_python)))
            summary["repointed"].append(provider_id)

    if not (adoptions or flags or unflags or repoints or seed_checks):
        return summary

    def apply(state: dict[str, Any]) -> None:
        installations = state.get("installations") or {}
        stored = registry(state)
        dropped_adoptions.clear()
        dropped_repoints.clear()
        for fingerprint, path in adoptions.items():
            # Checked again here, under the environment lock: a cleanup that
            # committed first may have removed the directory since the probes.
            if lock_held[0] and python_executable(Path(path)).exists():
                stored[fingerprint] = {"path": path}
            else:
                dropped_adoptions.append(fingerprint)
        for provider_id, (bundle_path, python_path, valid) in seed_checks.items():
            row = installations.get(provider_id)
            if not isinstance(row, dict) or (
                row.get("active_path"),
                row.get("python_path"),
            ) != (bundle_path, python_path):
                continue
            if valid:
                row.pop("needs_repair", None)
                if row.get("last_error") == NEEDS_REPAIR_MESSAGE:
                    row["last_error"] = _held_back_error(row)
            else:
                row["needs_repair"] = True
                if not row.get("last_error"):
                    row["last_error"] = NEEDS_REPAIR_MESSAGE
        for provider_id in flags:
            row = installations.get(provider_id)
            if isinstance(row, dict):
                row["needs_repair"] = True
                if not row.get("last_error"):
                    row["last_error"] = NEEDS_REPAIR_MESSAGE
        for provider_id, expected in unflags.items():
            if provider_id in flags:
                continue  # a check in this pass found it broken: the flag stays
            row = installations.get(provider_id)
            if (
                isinstance(row, dict)
                and row.get("state") != "removed"
                and all(
                    row.get(key) == expected.get(key)
                    for key in (
                        "python_path",
                        "active_version",
                        "active_path",
                        "active_data_key",
                    )
                )
            ):
                row.pop("needs_repair", None)
                # Only the repair message goes with the flag; any other error is not this check's to clear.
                if row.get("last_error") == NEEDS_REPAIR_MESSAGE:
                    row["last_error"] = _held_back_error(row)
        for provider_id, python_key, expected, new in repoints:
            row = installations.get(provider_id)
            if (
                lock_held[0]
                and Path(new).exists()
                and isinstance(row, dict)
                and row.get("state") != "removed"
                and not row.get("revoked")
                and not row.get("blocked")
                and all(
                    row.get(key) == expected.get(key)
                    for key in (
                        python_key,
                        "active_version",
                        "active_path",
                        "active_data_key",
                    )
                )
            ):
                row[python_key] = new
            else:
                dropped_repoints.append(provider_id)

    # A row or record that points at an environment is committed under the lock
    # a cleanup deletes under, with the target checked again inside it, so a
    # reference never lands on a directory a cleanup has removed.
    lock_held = [False]
    dropped_adoptions: list[str] = []
    dropped_repoints: list[str] = []
    with environment_lock() as held:
        lock_held[0] = bool(held)
        if not held:
            logger.warning(
                "Provider Hub: another process holds the environment lock, "
                "so no environment was adopted or repointed"
            )
        mutate_state(apply)
    for fingerprint in dropped_adoptions:
        for provider_id in adopted_by.get(fingerprint, []):
            if provider_id in summary["adopted"]:
                summary["adopted"].remove(provider_id)
    for provider_id in dropped_repoints:
        if provider_id in summary["repointed"]:
            summary["repointed"].remove(provider_id)
    return summary


def _row_uses(row: Any, python_path: str | None) -> bool:
    """Whether an installation row still runs from ``python_path`` (always true when none is named)."""
    if python_path is None:
        return True
    return isinstance(row, dict) and row.get("python_path") == python_path


def _held_back_error(row: dict[str, Any]) -> str | None:
    """What a row shows once its repair message is gone: the reason it was held back, while it is switched on."""
    from .closure import held_back_error

    return held_back_error(row)


def mark_needs_repair(provider_id: str, python_path: str | None = None) -> None:
    """Flag an installation whose worker failed its check. The error text stays as the worker gave it.

    With ``python_path``, only when the installation still runs from it: a check
    that ran against an interpreter a repair has since replaced says nothing
    about the installation.
    """

    def mark(state: dict[str, Any]) -> None:
        row = (state.get("installations") or {}).get(provider_id)
        if isinstance(row, dict) and _row_uses(row, python_path):
            row["needs_repair"] = True

    mutate_state(mark)


def clear_needs_repair(provider_id: str, python_path: str | None = None) -> None:
    """Drop the flag after the plugin's worker ran: its environment works."""

    def clear(state: dict[str, Any]) -> None:
        row = (state.get("installations") or {}).get(provider_id)
        if (
            _row_uses(row, python_path)
            and isinstance(row, dict)
            and row.pop("needs_repair", None)
        ):
            if row.get("last_error") == NEEDS_REPAIR_MESSAGE:
                row["last_error"] = _held_back_error(row)

    mutate_state(clear)


LEGACY_ENV_DIR = "envs"


def _hub_relative(
    root: str | Path, target: str | Path
) -> tuple[Path, tuple[str, ...]] | None:
    """The resolved hub directory and ``target`` as parts below it, or None.

    The comparison is lexical, so a symlink in the target's own spelling can
    never make it look like it is inside the hub. The caller then walks the
    parts with ``lstat``.
    """
    if has_parent_reference(target):
        return None
    hub = Path(path_key(root))
    candidate = Path(os.path.abspath(target))
    for base in (Path(os.path.abspath(root)), hub):
        try:
            return hub, candidate.relative_to(base).parts
        except ValueError:
            continue
    return None


def _is_env_layout(parts: tuple[str, ...]) -> bool:
    """``shared_envs/<name>`` or the old ``envs/<id>/<version>/<fingerprint>``.

    Anything shallower is a container directory, anything deeper is inside an
    environment: neither is an environment to remove.
    """
    if not parts or any(part in ("", ".", "..") for part in parts):
        return False
    return (parts[0] == SHARED_ENV_DIR and len(parts) == 2) or (
        parts[0] == LEGACY_ENV_DIR and len(parts) == 4
    )


def _walk_real_directories(hub: Path, parts: tuple[str, ...]) -> Path | None:
    """``hub / parts`` when every component is a real directory, never a symlink."""
    current = hub
    for part in parts:
        current = current / part
        try:
            mode = os.lstat(current).st_mode
        except OSError:
            return None
        if not stat.S_ISDIR(mode):
            return None
    return current


def _locate(
    root: str | Path, target: str | Path, *, env_layout: bool = True
) -> Path | None:
    """The directory to remove for ``target``, or None when it is not safe to.

    It must be strictly inside the hub (an environment directory, not a
    container), and no component of the way down from the hub may be a symlink.
    """
    located = _hub_relative(root, target)
    if located is None:
        return None
    hub, parts = located
    if env_layout and not _is_env_layout(parts):
        return None
    if not parts or any(part in ("", ".", "..") for part in parts):
        return None
    return _walk_real_directories(hub, parts)


def _overlaps(target: Path, others) -> bool:
    """Whether any of ``others`` is ``target``, inside it, or contains it."""
    for other in others:
        candidate = Path(other)
        if (
            candidate == target
            or target in candidate.parents
            or candidate in target.parents
        ):
            return True
    return False


def _removable_environment(
    root: str | Path, target: str | Path, protected, stuck: set | None = None
) -> Path | None:
    """The directory to remove for ``target``, or None when it is not safe to.

    Refused when the target is not an environment directory strictly inside the
    hub, when a symlink lies on the way to it, or when a referenced, recorded
    or pinned environment is the target, lies inside it or contains it. Removes
    nothing.
    """
    located = _locate(root, target)
    if located is None:
        return None
    if _overlaps(located, (*protected, *pinned_paths())):
        return None
    if processes_using_directory(located, stuck=stuck):
        # A process the worker's groups do not cover (one that started its own
        # session) still runs from it: leave it for a later run.
        logger.info(
            "Provider Hub: %s is still in use by a running process; not removed",
            located,
        )
        return None
    return located


def _remove_environment(
    root: str | Path, target: str | Path, protected, stuck: set | None = None
) -> bool:
    """Remove one environment directory if it is safe to. Callers hold ``environment_lock``."""
    located = _removable_environment(root, target, protected, stuck)
    if located is None:
        return False
    shutil.rmtree(located, ignore_errors=True)
    return True


class EnvironmentGone(RuntimeError):
    """The environment a row is about to point at was removed in the meantime."""


class EnvironmentLockUnavailable(EnvironmentGone):
    """The environment lock could not be had, so a row is not recorded without it."""


def environment_lock():
    """The lock every process takes to decide about, delete or record an environment.

    A cleanup reads the references, deletes and commits under it, and an install
    or repair takes it around the commit of a row that points at an environment.
    A reference committed by another process is therefore either seen by the
    cleanup or refused because its directory is already gone, never left
    pointing at a directory a cleanup removed. Yields False when the lock cannot
    be had.
    """
    return process_lock(provider_hub_dir() / ".environments.lock")


@contextlib.contextmanager
def recording_environment(env_path: str | Path):
    """Hold the environment lock while a row that points at ``env_path`` is committed.

    Raises ``EnvironmentLockUnavailable`` when the lock cannot be taken and
    ``EnvironmentGone`` when the interpreter is no longer there, so the row is
    never stored without the exclusion or against a directory a cleanup has
    removed.
    """
    with environment_lock() as held:
        if not held:
            # Without the lock a cleanup that already planned its removal could
            # delete this environment right after the row points at it.
            raise EnvironmentLockUnavailable(
                f"the environment {env_path} was not recorded: the environment lock could not be taken"
            )
        if not python_executable(env_path).exists():
            raise EnvironmentGone(
                f"the environment {env_path} was removed before it could be recorded"
            )
        yield


def is_environment_path(root: str | Path, target: str | Path) -> bool:
    """Whether ``target`` is spelled as an environment directory under the hub."""
    located = _hub_relative(root, target)
    return located is not None and _is_env_layout(located[1])


def remove_inside_hub(root: str | Path, target: str | Path) -> bool:
    """Remove a staged bundle directory, only when it is strictly inside the hub without a symlink on the way."""
    located = _locate(root, target, env_layout=False)
    if located is None:
        return False
    shutil.rmtree(located, ignore_errors=True)
    return True


class StateUnreadable(RuntimeError):
    """The stored installation inventory is missing or malformed, so nothing may be deleted on its say-so."""


def validate_inventory(document: Any) -> None:
    """Refuse a state document whose installation inventory cannot be trusted.

    A cleanup deletes whatever the inventory does not reference, so an inventory
    that is absent, of the wrong type, or has a row it cannot read must stop it:
    treating that as "nothing is referenced" would delete every environment.
    """
    if corrupt_copies():
        raise StateUnreadable(
            "a copy of a damaged state document is kept beside the state; remove it once the state is checked"
        )
    if not isinstance(document, dict):
        raise StateUnreadable("the state document is not an object")
    installations = document.get("installations")
    if not isinstance(installations, dict):
        raise StateUnreadable("the state has no installation inventory")
    for provider_id, row in installations.items():
        if not isinstance(row, dict):
            raise StateUnreadable(f"the installation {provider_id!r} is not readable")
        for key in ("python_path", "staged_python_path"):
            if row.get(key) is not None and not isinstance(row[key], str):
                raise StateUnreadable(
                    f"the installation {provider_id!r} has an unreadable {key}"
                )
    envs = document.get(ENV_REGISTRY_KEY)
    if envs is not None and not isinstance(envs, dict):
        raise StateUnreadable("the environment record is not readable")


def _checked_state() -> dict[str, Any]:
    """The current state, only if its inventory validates. Raises ``StateUnreadable`` or the read error.

    A hub that has never written a state document has nothing recorded, which is
    a fresh install and not a damaged one: it reads as the default.
    """
    if corrupt_copies():
        raise StateUnreadable(
            "a copy of a damaged state document is kept beside the state"
        )
    try:
        document = read_state_document()
    except FileNotFoundError:
        return load_state()
    validate_inventory(document)
    return load_state()


def discard_if_unused(root: str | Path, env_path: str | Path) -> bool:
    """Remove an environment a failed or stopped install built, unless something uses it.

    Referenced, recorded and pinned environments stay. Call it after
    ``venv.release_pins`` so this install's own hold does not count.
    """
    with _ENV_LOCK, environment_lock() as held:
        if not held:
            logger.warning(
                "Provider Hub: another process holds the environment lock, so no environment was removed"
            )
            return False
        try:
            state = _checked_state()
        except (StateUnreadable, OSError, ValueError):
            logger.warning(
                "Provider Hub: the state could not be read, so no environment was removed",
                exc_info=True,
            )
            return False
        return _remove_environment(root, env_path, protected_env_paths(state))


def _legacy_environment_dirs(root: Path) -> list[Path]:
    """Every directory where an unrecorded environment can sit, without following a symlink.

    A container that is a symlink is not entered; a symlink entry is skipped.
    """
    hub = Path(path_key(root))

    def children(parent: Path, parts: tuple[str, ...]) -> list[Path]:
        if _walk_real_directories(hub, parts) is None:
            return []
        try:
            with os.scandir(parent) as entries:
                return sorted(
                    parent / entry.name
                    for entry in entries
                    if entry.is_dir(follow_symlinks=False)
                )
        except OSError:
            return []

    found = children(root / SHARED_ENV_DIR, (SHARED_ENV_DIR,))
    for provider in children(root / LEGACY_ENV_DIR, (LEGACY_ENV_DIR,)):
        for version in children(provider, (LEGACY_ENV_DIR, provider.name)):
            found.extend(
                children(version, (LEGACY_ENV_DIR, provider.name, version.name))
            )
    return sorted(found)


def cleanup_environments(root: str | Path) -> list[str]:
    """Remove environments no installation references. Never call this during boot.

    Covers the recorded environments, the unrecorded directories under
    ``shared_envs`` and the old per-provider directories
    (``envs/<id>/<version>/<fingerprint>``). An environment an install is using
    right now is pinned and stays. Only environment directories strictly inside
    ``root`` are removed, reached without crossing a symlink, and never one that
    contains or sits inside a referenced or pinned environment.

    The decision is a plain change to the document. Directories go only after
    that change is committed, under the environment lock, so a cleanup that
    loses a race removes nothing.
    """
    root = Path(root)
    planned: list[tuple[str, Path]] = []
    stuck: set[tuple[str, int]] = (
        set()
    )  # processes that stayed unreadable earlier in this pass

    def plan(state: dict[str, Any]) -> None:
        planned.clear()
        stuck.clear()
        chosen: set[Path] = set()

        def choose(path: str | Path, protected) -> bool:
            located = _removable_environment(root, path, protected, stuck)
            if located is None:
                return False
            if located not in chosen:
                chosen.add(located)
                planned.append((str(path), located))
            return True

        referenced = referenced_env_paths(state)
        envs = registry(state)
        for fingerprint, entry in list(envs.items()):
            path = entry.get("path") if isinstance(entry, dict) else None
            if not isinstance(path, str):
                del envs[fingerprint]
                continue
            if path_key(path) in referenced or is_pinned(path):
                continue
            if os.path.lexists(path) and not choose(path, referenced):
                continue
            del envs[fingerprint]
        recorded = {
            path_key(entry["path"])
            for entry in envs.values()
            if isinstance(entry, dict) and isinstance(entry.get("path"), str)
        }
        # Environments built into a new directory leave the replaced one behind,
        # and a failed install can leave one nothing recorded. Both are swept
        # here once nothing references or pins them.
        for old in _legacy_environment_dirs(root):
            choose(old, referenced | recorded)

    # The decision, the state write and the deletion happen under the lock an
    # install takes to read the record and pin, and under the one every process
    # takes around recording an environment.
    with _ENV_LOCK, environment_lock() as held:
        if not held:
            logger.warning(
                "Provider Hub: another process holds the environment lock, so no environment was removed"
            )
            return []
        try:
            mutate_state_checked(plan, validate_inventory)
        except (StateUnreadable, StateConflictError, OSError, ValueError):
            logger.warning(
                "Provider Hub: the state could not be read, so no environment was removed",
                exc_info=True,
            )
            return []
        removed: list[str] = []
        for path, located in planned:
            shutil.rmtree(located, ignore_errors=True)
            removed.append(path)
    return removed
