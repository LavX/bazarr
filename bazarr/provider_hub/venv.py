# coding=utf-8
from __future__ import annotations

import contextlib
import hashlib
import os
import platform
import stat
import subprocess
import sys
import sysconfig
import threading
import time
import uuid

from collections import Counter
from collections.abc import Iterator
from pathlib import Path

from .bundled_wheels import BundledWheelsError, verified_wheels_dir
from .manifest import ValidatedManifest


# Serialize venv creation process-wide. A large catalog update can fan many provider
# installs across the jobs queue / Flask threads at once; each builds a venv (python -m
# venv + pip install), and a concurrent burst can exceed a container memory limit and trip
# the OOM killer. Holding this lock around the heavy subprocess work caps peak memory to a
# single venv build at a time. Builds are idempotent and cached, so serializing only slows
# the rare bulk-install burst, not normal operation.
_INSTALL_LOCK = threading.Lock()


# An install pins the bundle and environment it prepares until its row is
# recorded, so cleanup on another thread cannot delete files it is about to use.
_ENV_LOCK = threading.RLock()
_PINS: Counter[str] = Counter()
_SCOPE = threading.local()

SHARED_ENV_DIR = "shared_envs"

# Written into an environment once its packages are installed and consistent. An
# environment no record names is only reused when it carries this file, so the
# leftovers of an interrupted build are never mistaken for a finished one.
COMPLETE_MARKER = ".bazarr-env-complete"

# One lock per fingerprint. It covers choosing the directory for a dependency
# set, building it and the consistency check that follows, so two installs with
# the same dependencies never both build into the same directory.
_FINGERPRINT_LOCKS: dict[str, threading.Lock] = {}
_FINGERPRINT_LOCKS_GUARD = threading.Lock()


def _fingerprint_lock(fingerprint: str) -> threading.Lock:
    with _FINGERPRINT_LOCKS_GUARD:
        return _FINGERPRINT_LOCKS.setdefault(fingerprint, threading.Lock())


class PluginEnvironmentError(RuntimeError):
    """Raised when a Provider Hub environment cannot be built."""


@contextlib.contextmanager
def pin_scope() -> Iterator[None]:
    """Keep this install's bundle and environment pins on the current thread.

    The pins are released when the scope ends, which is after the installation
    that uses the environment has been recorded or has failed.
    """
    held: list[str] = []
    previous = getattr(_SCOPE, "held", None)
    _SCOPE.held = held
    try:
        yield
    finally:
        _SCOPE.held = previous
        with _ENV_LOCK:
            for key in held:
                _PINS[key] -= 1
                if _PINS[key] <= 0:
                    del _PINS[key]
            held.clear()


def path_key(path: str | os.PathLike[str]) -> str:
    """One spelling of a directory, so a symlinked or unnormalized path compares equal."""
    try:
        return str(Path(path).resolve())
    except OSError:
        return str(Path(path))


def _pin(path: Path) -> None:
    held = getattr(_SCOPE, "held", None)
    if held is None:
        return
    with _ENV_LOCK:
        key = path_key(path)
        _PINS[key] += 1
        held.append(key)


def release_pins() -> None:
    """End this thread's holds early, for a failed or stopped install about to
    decide what to remove. Other threads' holds stay."""
    held = getattr(_SCOPE, "held", None)
    if not held:
        return
    with _ENV_LOCK:
        for key in held:
            _PINS[key] -= 1
            if _PINS[key] <= 0:
                del _PINS[key]
        held.clear()


def is_pinned(path: str | os.PathLike[str]) -> bool:
    with _ENV_LOCK:
        return _PINS.get(path_key(path), 0) > 0


def hold_environment(env_path: str | os.PathLike[str]):
    """Pin an environment until the returned callable is called, from any thread.

    For workers that outlive the install scope that started them: a cleanup
    leaves the environment alone while any of them may still run from it. The
    release is safe to call more than once.
    """
    key = path_key(env_path)
    with _ENV_LOCK:
        _PINS[key] += 1
    released = threading.Event()

    def release() -> None:
        with _ENV_LOCK:
            if released.is_set():
                return
            released.set()
            _PINS[key] -= 1
            if _PINS[key] <= 0:
                del _PINS[key]

    return release


def pinned_paths() -> set[str]:
    """Every path an install in flight holds right now."""
    with _ENV_LOCK:
        return {key for key, count in _PINS.items() if count > 0}


def environment_fingerprint(manifest: ValidatedManifest) -> str:
    """The key an environment is shared under.

    It covers the dependency set and what a compiled wheel depends on, the
    platform, the machine architecture and the interpreter's ABI (its cache tag
    and SOABI, which tells a free-threaded build from a regular one), so a config
    directory moved to another architecture never reuses an environment built
    for the first. It does not cover the provider id or the version, so plugins with the same dependencies resolve to one key. The
    requirement lines are sorted, so their order does not matter.
    """
    digest = hashlib.sha256()
    for line in sorted(
        {requirement.pip_line for requirement in manifest.dependency_requirements}
    ):
        digest.update(line.encode("utf-8"))
        digest.update(b"\n")
    digest.update(sys.platform.encode("utf-8"))
    digest.update((sys.implementation.cache_tag or "").encode("utf-8"))
    digest.update((sysconfig.get_config_var("SOABI") or "").encode("utf-8"))
    digest.update(platform.machine().lower().encode("utf-8"))
    return digest.hexdigest()[:16]


def python_executable(env_path: str | os.PathLike[str]) -> Path:
    return Path(env_path) / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


_PIP_CHECK_LIMIT = 60.0


def _passes_pip_check(
    env_path: Path, deadline: float | None = None, provider_id: str = ""
) -> bool:
    """Whether the environment's installed packages are consistent. Local only.

    ``deadline`` is the install's absolute ``time.monotonic()`` budget. The check
    never runs past it: an exhausted budget raises, and a check cut short by the
    budget raises too instead of reading as a failed check, which would send the
    caller on to a build it has no time for.
    """
    limit = _PIP_CHECK_LIMIT
    if deadline is not None:
        left = deadline - time.monotonic()
        if left <= 0:
            raise PluginEnvironmentError(
                f"Provider Hub install for {provider_id} exceeded its time budget"
            )
        limit = min(limit, left)
    try:
        subprocess.run(
            [str(python_executable(env_path)), "-m", "pip", "check"],
            check=True,
            capture_output=True,
            env={"PATH": os.environ.get("PATH", ""), "PYTHONNOUSERSITE": "1"},
            cwd=str(env_path),
            timeout=limit,
        )
    except subprocess.TimeoutExpired as error:
        if deadline is not None and time.monotonic() >= deadline:
            raise PluginEnvironmentError(
                f"Provider Hub install for {provider_id} exceeded its time budget"
            ) from error
        return False
    except (subprocess.SubprocessError, OSError):
        return False
    return True


def has_parent_reference(path: str | os.PathLike[str]) -> bool:
    """Whether the path, as written, has a ``..`` component.

    Checked on the raw spelling, before any normalisation: collapsing ``a/link/..``
    to ``a`` hides the directory the operating system will actually step into.
    """
    return any(part == ".." for part in Path(path).parts)


BUNDLE_DIR = "bundles"


def _validated_below(
    root, path, containers: tuple[str, ...], minimum_parts: int
) -> Path | None:
    if has_parent_reference(path):
        return None
    candidate_str = os.path.abspath(path)
    hub_abs = os.path.abspath(root)
    hub_real = os.path.realpath(root)
    if not (
        candidate_str.startswith(hub_abs + os.sep)
        or candidate_str.startswith(hub_real + os.sep)
    ):
        return None
    candidate = Path(candidate_str)
    hub = Path(path_key(root))
    for base in (Path(os.path.abspath(root)), hub):
        try:
            parts = candidate.relative_to(base).parts
        except ValueError:
            continue
        break
    else:
        return None
    if len(parts) < minimum_parts or parts[0] not in containers:
        return None
    current = hub
    for part in parts:
        current = current / part
        try:
            mode = os.lstat(current).st_mode
        except FileNotFoundError:
            break
        except OSError:
            return None
        if stat.S_ISLNK(mode):
            return None
    return candidate


def validated_hub_path(
    root: str | os.PathLike[str], path: str | os.PathLike[str]
) -> Path | None:
    """``path`` as an absolute path, if it is below the hub's own ``shared_envs`` or ``envs`` by real directories only.

    The path that comes back is the one to use: the check and whoever runs
    something from it never look at different spellings. A ``..`` anywhere in the
    raw path refuses it. The comparison is against the hub itself, not against
    whatever the container directories resolve to, and a symlink anywhere on the
    way down fails it: a ``shared_envs`` that points outside the hub must not make
    outside paths look like the hub's own.
    """
    return _validated_below(root, path, (SHARED_ENV_DIR, "envs"), 2)


def validated_bundle_path(
    root: str | os.PathLike[str], path: str | os.PathLike[str] | None
) -> Path | None:
    """A plugin bundle directory from the state, if it is below the hub's ``bundles`` area by real directories only.

    The same rules as for environments (no ``..``, no symlinked component), and
    the path returned is the one to use as a working directory, to verify, or to
    clean.
    """
    if not path:
        return None
    return _validated_below(root, path, (BUNDLE_DIR,), 2)


def _read_nul_separated(path: str) -> list[str]:
    with open(path, "rb") as handle:
        return [
            item.decode("utf-8", "replace")
            for item in handle.read().split(b"\0")
            if item
        ]


# A process in the middle of exec or exit is briefly unreadable; re-check such
# processes a few times (about 100 ms in all) before treating them as in use.
_UNREADABLE_RETRIES = 3
_UNREADABLE_PAUSE = 0.033
# The process flag of a kernel thread, field 9 of /proc/PID/stat.
_PF_KTHREAD = 0x00200000


def _candidate_pids(proc: str) -> list[str]:
    """The process ids listed under ``proc``. Raises ``OSError`` when it cannot be listed.

    A seam of its own so tests can narrow the scan to the processes they own.
    """
    return [name for name in os.listdir(proc) if name.isdigit()]


def processes_using_directory(
    directory: str | os.PathLike[str],
    proc: str = "/proc",
    stuck: set[tuple[str, int]] | None = None,
) -> bool | None:
    """Whether any other live process runs from, has open, or maps something under ``directory``.

    Looks at each process's executable, working directory, open files, mapped
    files, command line and environment (Linux ``/proc``). This sees what the worker's process groups
    cannot: a child that started its own session is in none of them. A process
    that cannot be read but belongs to this user and began after this process
    counts as using it, once a few short re-checks have not made it readable.
    ``None`` when there is no ``/proc`` at all to look at, so the caller keeps
    its other safeguards. A ``/proc`` that exists but cannot be listed right now
    (too many open files, no memory) is not "nothing to look at": it counts as
    in use.

    ``stuck`` is for a caller that checks several directories in one pass: a
    process that stayed unreadable through the re-checks is recorded in it as
    (pid, start time), and a later call with the same set counts it as in use
    at once instead of waiting through the re-checks again.
    """
    try:
        entries = _candidate_pids(proc)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        return True
    roots = {os.path.abspath(directory), os.path.realpath(directory)}
    prefixes = tuple(root.rstrip(os.sep) + os.sep for root in roots)

    def under(path: str) -> bool:
        path = path.removesuffix(" (deleted)")
        return path in roots or path.startswith(prefixes)

    def started_at(pid: str) -> int | None:
        """The process's start time in clock ticks since boot, readable even when its other files are not."""
        try:
            with open(
                os.path.join(proc, pid, "stat"), encoding="utf-8", errors="replace"
            ) as handle:
                return int(handle.read().rsplit(")", 1)[1].split()[19])
        except (OSError, ValueError, IndexError):
            return None

    def inspect(name: str) -> bool:
        """Whether this process uses the directory. A ``PermissionError`` means it could not be read."""
        base = os.path.join(proc, name)
        for link in ("exe", "cwd"):
            if under(os.readlink(os.path.join(base, link))):
                return True
        for descriptor in os.listdir(os.path.join(base, "fd")):
            try:
                if under(os.readlink(os.path.join(base, "fd", descriptor))):
                    return True
            except FileNotFoundError:
                continue  # closed since the listing
        with open(
            os.path.join(base, "maps"), encoding="utf-8", errors="replace"
        ) as maps:
            for line in maps:
                fields = line.rstrip("\n").split(None, 5)
                if len(fields) == 6 and under(fields[5]):
                    return True
        # A symlinked venv's python is the host's python as far as the files
        # above go, so look at how it was started as well: the path it was
        # run by, and the environment it carries.
        if any(
            under(argument)
            for argument in _read_nul_separated(os.path.join(base, "cmdline"))
        ):
            return True
        for entry in _read_nul_separated(os.path.join(base, "environ")):
            key, _, value = entry.partition("=")
            if key in ("VIRTUAL_ENV", "PYTHONHOME") and under(value):
                return True
            if key in ("PATH", "PYTHONPATH") and any(
                under(item) for item in value.split(os.pathsep) if item
            ):
                return True
        return False

    mine = os.getpid()
    my_start = started_at(str(mine))
    uid = os.getuid() if hasattr(os, "getuid") else None

    def gone(name: str, error: OSError) -> bool:
        """Whether the process is confirmed to have exited, given the error that its look ended with."""
        if isinstance(error, (ProcessLookupError, FileNotFoundError)):
            try:
                os.lstat(os.path.join(proc, name))
            except FileNotFoundError:
                return True  # the entry is gone (a missing file alone is not a missing process, and a pid can be reused)
            except OSError:
                pass  # cannot tell, so it is not a confirmed exit

        def stat_fields() -> list[str]:
            """The stat fields after the command name, which may itself hold spaces and parentheses."""
            with open(
                os.path.join(proc, name, "stat"), encoding="utf-8", errors="replace"
            ) as handle:
                return handle.read().rsplit(")", 1)[1].split()

        # A kernel thread has no executable, files or user memory to be using
        # anything with, and its links read as missing.
        try:
            if int(stat_fields()[6]) & _PF_KTHREAD:
                return True
        except (OSError, IndexError, ValueError):
            pass  # cannot tell, so it is not a confirmed kernel thread

        # A zombie whose only thread is the leader has released its files and
        # memory, but its entry stays until it is reaped and reads as missing.
        # The state and start time are read before and after the task list, so
        # a zombie that is reaped and whose pid is reused cannot be mixed up
        # with the process that took its place.
        def identity() -> tuple[str, str]:
            fields = stat_fields()
            return fields[0], fields[19]

        try:
            before = identity()
            tasks = os.listdir(os.path.join(proc, name, "task"))
            return before[0] == "Z" and tasks == [name] and identity() == before
        except (OSError, IndexError):
            return False

    # Processes that could not be read, or not read through, and could be ours.
    # A process in the middle of exec or exit is briefly unreadable too, so these
    # are looked at again a few times before they count.
    unreadable: list[str] = []
    for name in entries:
        if int(name) == mine:
            continue
        owned: bool | None = None  # None: unknown, which is treated as possibly ours
        try:
            try:
                if uid is not None:
                    owned = os.stat(os.path.join(proc, name)).st_uid == uid
            except OSError:
                pass  # ownership stays unknown; the look below decides whether it matters
            if inspect(name):
                return True
        except OSError as error:
            if gone(name, error):
                continue  # the process ended while it was being looked at
            # Whatever the error, it may be something a worker started. Only a
            # process that is not confirmed foreign and not confirmed older than
            # this one can be (a worker runs as this user and its children start
            # later; the desktop session, the agents and the like that were
            # already running cannot be). Unknown counts as possibly ours and newer.
            began = started_at(name)
            if owned is not False and (
                began is None or my_start is None or began >= my_start
            ):
                if stuck is not None and began is not None and (name, began) in stuck:
                    return True  # unreadable through the re-checks a moment ago in this pass
                unreadable.append(name)
    for _ in range(_UNREADABLE_RETRIES):
        if not unreadable:
            break
        time.sleep(_UNREADABLE_PAUSE)
        still_unreadable = []
        for name in unreadable:
            try:
                if inspect(name):
                    return True
            except OSError as error:
                if not gone(name, error):
                    still_unreadable.append(name)
        unreadable = still_unreadable
    # Still alive and still not readable: fail closed, it counts as in use.
    if stuck is not None:
        for name in unreadable:
            began = started_at(name)
            if began is not None:
                stuck.add((name, began))
    return bool(unreadable)


def path_inside_hub(root: str | os.PathLike[str], path: str | os.PathLike[str]) -> bool:
    return validated_hub_path(root, path) is not None


def _link_target_trusted(env_dir: Path, python_path: Path) -> bool:
    """Follow the interpreter's symlinks hop by hop.

    Every hop must be named inside the environment, or lead into the host's own
    Python tree (the ``python -> python3.x -> /usr/bin/python3.x`` of a normal
    venv; the host tree may itself be reached through directory links such as
    ``/bin``). A hop that detours through anywhere else is refused even if the
    chain comes back, because that place can be repointed after the check.
    """
    env_real = os.path.realpath(env_dir)
    env_abs = os.path.abspath(env_dir)
    env_real_path = Path(env_real)
    env_roots = {env_real_path, Path(env_abs)}
    host_root_strs: set[str] = set()
    for prefix in {sys.base_prefix, sys.base_exec_prefix}:
        if prefix:
            host_root_strs.add(os.path.realpath(prefix))
            host_root_strs.add(os.path.abspath(prefix))

    def real_below_the_environment(path: Path) -> bool:
        """No directory between the environment and ``path`` is a symlink (the last component is the hop itself)."""
        for root in env_roots:
            if path.is_relative_to(root):
                parts = path.relative_to(root).parts
                break
        else:
            return False
        current = root
        for part in parts[:-1]:
            current = current / part
            try:
                if stat.S_ISLNK(os.lstat(current).st_mode):
                    return False
            except FileNotFoundError:
                return True
            except OSError:
                return False
        return True

    current_str = os.path.abspath(python_path)
    for _ in range(40):
        current = Path(current_str)
        # A directory link inside the environment would carry a hop outside
        # while every name on the way still reads as the environment's own.
        if not real_below_the_environment(current):
            return False
        # Re-anchor the parent directory via realpath after verifying no symlinked
        # directories exist below env_dir, and enforce explicit containment under env_real.
        parent_real = os.path.realpath(os.path.dirname(current_str))
        name = os.path.basename(current_str)
        if not name or name in (".", ".."):
            return False
        safe_current = os.path.join(parent_real, name)
        if not (
            safe_current.startswith(env_real + os.sep)
            and Path(safe_current).is_relative_to(env_real_path)
        ):
            return False
        if not os.path.islink(safe_current):
            return True
        link = os.readlink(safe_current)
        if has_parent_reference(link):
            return False
        target_str = os.path.abspath(os.path.join(os.path.dirname(safe_current), link))
        target = Path(target_str)
        if any(target.is_relative_to(root) for root in env_roots):
            current_str = target_str
            continue
        real_target_str = os.path.realpath(target_str)
        if not any(
            real_target_str.startswith(root_str + os.sep)
            and Path(real_target_str).is_relative_to(Path(root_str))
            for root_str in host_root_strs
        ):
            return False
        return not os.path.islink(real_target_str)
    return False


def validated_interpreter(
    root: str | os.PathLike[str], python_path: str | os.PathLike[str]
) -> Path | None:
    """The interpreter path to run, if it is one the hub built and may run; otherwise None.

    The environment directory must be the hub's own (see ``validated_hub_path``),
    its ``bin`` or ``Scripts`` directory must be a real directory inside it, not
    a symlink, and the interpreter must be a file there, or a symlink that stays
    inside the environment or leads to the host's own Python tree, as the
    ``python -> python3.x`` links of a normal venv do. No ``..`` may appear in the
    path or in any link on the way. Whatever runs the interpreter uses the path
    returned here, never the string it was given.
    """
    if has_parent_reference(python_path):
        return None
    interpreter_str = os.path.abspath(python_path)
    hub_abs = os.path.abspath(root)
    hub_real = os.path.realpath(root)
    if not (
        interpreter_str.startswith(hub_abs + os.sep)
        or interpreter_str.startswith(hub_real + os.sep)
    ):
        return None
    interpreter = Path(interpreter_str)
    env_dir = validated_hub_path(root, interpreter.parent.parent)
    if env_dir is None:
        return None
    try:
        if not stat.S_ISDIR(os.lstat(interpreter.parent).st_mode):
            return None
    except FileNotFoundError:
        # Nothing there to run; whoever uses the path finds that out itself.
        return interpreter
    except OSError:
        return None
    return interpreter if _link_target_trusted(env_dir, interpreter) else None


def interpreter_inside_hub(
    root: str | os.PathLike[str], python_path: str | os.PathLike[str]
) -> bool:
    return validated_interpreter(root, python_path) is not None


class PluginEnvironment:
    """Build and validate an isolated venv for a set of Provider Hub dependencies.

    Plugins whose dependency sets are identical share one environment. A shared
    environment is never changed for one plugin: a different dependency set has a
    different fingerprint and gets its own environment.
    """

    def __init__(self, root: str | os.PathLike[str]):
        self.root = Path(root)

    def _fingerprint(self, manifest: ValidatedManifest) -> str:
        return environment_fingerprint(manifest)

    def path_for(self, manifest: ValidatedManifest) -> Path:
        return self.root / SHARED_ENV_DIR / self._fingerprint(manifest)

    def _inside_hub(self, path: Path) -> bool:
        return path_inside_hub(self.root, path)

    def _recorded_path(self, manifest: ValidatedManifest) -> Path | None:
        """The environment recorded for this dependency set, whether or not it is intact.

        A recorded path outside the hub's own environment directories is ignored,
        so a hand-edited state document cannot make an install build somewhere else.
        """
        from .state import load_state

        entry = (load_state().get("plugin_envs") or {}).get(self._fingerprint(manifest))
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            return None
        return validated_hub_path(self.root, entry["path"])

    def _fresh_path(self, manifest: ValidatedManifest) -> Path:
        return (
            self.root
            / SHARED_ENV_DIR
            / f"{self._fingerprint(manifest)}-{uuid.uuid4().hex[:8]}"
        )

    def install(
        self,
        manifest: ValidatedManifest,
        timeout: float | None = None,
        *,
        rebuild: bool = False,
        bundle_path: str | os.PathLike[str] | None = None,
        cache_only: bool = False,
    ) -> Path:
        """Return the venv for this dependency set, building it only when needed.

        An environment is immutable once built: nothing is ever installed into a
        directory that already holds one, and nothing is built over it. A recorded
        environment that is intact is reused as it is, with no install and no
        network. When the recorded one fails ``pip check``, has lost its
        interpreter, or ``rebuild`` is set, a new directory is built and the
        caller records it once it passes the worker check; the old one stays for
        a cleanup to remove when nothing references it. With no record, a
        finished environment already sitting in the canonical directory (a
        concurrent install of the same dependencies built it) is reused too.

        The choice of directory and the build happen under a lock per
        fingerprint, so two installs of one dependency set never build into the
        same directory. When ``timeout`` is set it is a hard wall-clock budget for
        the whole install (shared across the lock waits and the venv/pip
        subprocesses): the startup auto-install passes its remaining budget so
        one stuck pip/venv step can't block boot indefinitely. ``None`` (manual
        installs) leaves it unbounded.

        ``bundle_path`` is the staged bundle. When it carries wheels of its own
        (``wheels/``), a build installs exactly those, offline and against the
        hashes the lock declares, and never reaches an index; wheels that
        disagree with the lock refuse the install, even when an environment could
        be reused. A bundle without wheels, or no ``bundle_path``, installs from
        the index unless ``cache_only`` is set.
        """
        wheels_dir = None
        if bundle_path is not None:
            try:
                wheels_dir = verified_wheels_dir(manifest, bundle_path)
            except BundledWheelsError as error:
                raise PluginEnvironmentError(
                    f"Provider Hub will not install {manifest.provider_id}: its bundled wheels do not match its lock: {error}"
                ) from error
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        lock = _fingerprint_lock(self._fingerprint(manifest))
        if deadline is None:
            lock.acquire()
        elif not lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise PluginEnvironmentError(
                f"Provider Hub install for {manifest.provider_id} timed out waiting for another install of the same dependencies"
            )
        try:
            return self._install_locked(
                manifest, deadline, rebuild, wheels_dir, cache_only=cache_only
            )
        finally:
            lock.release()

    def _install_locked(
        self,
        manifest: ValidatedManifest,
        deadline: float | None,
        rebuild: bool,
        wheels_dir: Path | None = None,
        *,
        cache_only: bool = False,
    ) -> Path:
        canonical = self.path_for(manifest)
        # Read the record, look at the canonical directory and pin in one step
        # under the lock a cleanup holds while it decides, so the environment
        # cannot vanish in between.
        with _ENV_LOCK:
            reusable = self._recorded_path(manifest)
            if (
                reusable is None
                and self._inside_hub(canonical)
                and self._is_complete(canonical)
            ):
                reusable = canonical
            if reusable is not None and python_executable(reusable).exists():
                # An interpreter that leads outside the hub is never reused or run for the check.
                checked = validated_interpreter(self.root, python_executable(reusable))
                reusable = checked.parent.parent if checked is not None else None
            if reusable is not None:
                _pin(reusable)
            canonical_free = not os.path.lexists(canonical)
        if (
            not rebuild
            and reusable is not None
            and python_executable(reusable).exists()
            and _passes_pip_check(reusable, deadline, manifest.provider_id)
        ):
            return reusable
        if cache_only and manifest.dependency_requirements and wheels_dir is None:
            raise PluginEnvironmentError(
                f"No verified offline dependencies are cached for {manifest.provider_id}"
            )
        if rebuild:
            return self._build(
                manifest, deadline, self._fresh_path(manifest), wheels_dir
            )
        if reusable is None:
            return self._build(
                manifest,
                deadline,
                canonical if canonical_free else self._fresh_path(manifest),
                wheels_dir,
            )
        return self._build(manifest, deadline, self._fresh_path(manifest), wheels_dir)

    @staticmethod
    def _is_complete(env_path: Path) -> bool:
        return (
            python_executable(env_path).exists()
            and (env_path / COMPLETE_MARKER).is_file()
        )

    def _build(
        self,
        manifest: ValidatedManifest,
        deadline: float | None,
        env_path: Path,
        wheels_dir: Path | None = None,
    ) -> Path:
        """Build ``env_path``. ``deadline`` is the install's absolute ``time.monotonic()`` budget.

        With ``wheels_dir`` the packages come from those wheels alone.
        """

        def _remaining() -> float | None:
            if deadline is None:
                return None
            left = deadline - time.monotonic()
            if left <= 0:
                raise PluginEnvironmentError(
                    f"Provider Hub install for {manifest.provider_id} exceeded its time budget"
                )
            return left

        if not self._inside_hub(env_path):
            raise PluginEnvironmentError(
                f"Provider Hub will not build an environment outside its own directory: {env_path}"
            )
        with _ENV_LOCK:
            _pin(env_path)
        # A directory is only ever built once. One that is already there belongs
        # to an environment something may be running from.
        try:
            env_path.mkdir(parents=True, exist_ok=False)
        except FileExistsError as error:
            raise PluginEnvironmentError(
                f"Provider Hub environment directory already exists: {env_path}"
            ) from error

        python_exe = python_executable(env_path)
        # Serialize the heavy venv/pip subprocess work process-wide (see _INSTALL_LOCK).
        # Bound the wait by the remaining budget so a timed (startup) install can't block
        # forever behind a long-running unbounded (manual) install holding the lock.
        lock_wait = _remaining()
        if lock_wait is None:
            _INSTALL_LOCK.acquire()
        elif not _INSTALL_LOCK.acquire(timeout=lock_wait):
            raise PluginEnvironmentError(
                f"Provider Hub install for {manifest.provider_id} timed out waiting for the install lock"
            )
        try:
            subprocess.run(
                [sys.executable, "-m", "venv", str(env_path)],
                check=True,
                timeout=_remaining(),
            )

            if manifest.dependency_requirements:
                requirements_path = env_path / "requirements.txt"
                requirements_path.write_text(
                    "\n".join(
                        requirement.pip_line
                        for requirement in manifest.dependency_requirements
                    )
                    + "\n",
                    encoding="utf-8",
                )
                cmd = [
                    str(python_exe),
                    "-m",
                    "pip",
                    "install",
                    "--disable-pip-version-check",
                    "--no-warn-script-location",
                    "--require-hashes",
                ]
                env = {
                    "PATH": os.environ.get("PATH", ""),
                    "PYTHONNOUSERSITE": "1",
                }
                if wheels_dir is None:
                    cmd += ["--prefer-binary", "-r", str(requirements_path)]
                    subprocess.run(
                        cmd,
                        check=True,
                        env=env,
                        cwd=str(env_path),
                        timeout=_remaining(),
                    )
                else:
                    # The bundle's own wheels and nothing else: no index, no pip configuration that could add
                    # one, no source builds and no resolution. The lock is the whole closure, and the wheels'
                    # own requirements were checked against it before this point.
                    cmd += [
                        "--no-index",
                        "--no-deps",
                        "--find-links",
                        str(wheels_dir),
                        "--only-binary",
                        ":all:",
                        "-r",
                        str(requirements_path),
                    ]
                    env["PIP_CONFIG_FILE"] = os.devnull
                    try:
                        subprocess.run(
                            cmd,
                            check=True,
                            env=env,
                            cwd=str(env_path),
                            timeout=_remaining(),
                            capture_output=True,
                            text=True,
                        )
                    except subprocess.CalledProcessError as error:
                        tail = " ".join((error.stderr or "").strip().splitlines()[-3:])
                        raise PluginEnvironmentError(
                            f"Provider Hub could not install {manifest.provider_id} from the wheels in its bundle "
                            f"(pip exited with {error.returncode}){': ' + tail if tail else ''}"
                        ) from error

            subprocess.run(
                [str(python_exe), "-m", "pip", "check"],
                check=True,
                env={"PATH": os.environ.get("PATH", ""), "PYTHONNOUSERSITE": "1"},
                cwd=str(env_path),
                timeout=_remaining(),
            )
            (env_path / COMPLETE_MARKER).write_text("", encoding="utf-8")
        except subprocess.TimeoutExpired as error:
            raise PluginEnvironmentError(
                f"Provider Hub install for {manifest.provider_id} timed out"
            ) from error
        finally:
            _INSTALL_LOCK.release()
        return env_path
