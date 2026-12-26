# coding=utf-8

import importlib
import importlib.util
from importlib import metadata
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from literals import ENV_RESTARTFILE, EXIT_NORMAL, EXIT_REQUIREMENTS_ERROR
from utilities.cpu_features import numpy_engines_usable


RUNTIME_IMPORTS = (
    "setuptools",
    "aiohttp",
    "alembic",
    "apprise",
    "apscheduler",
    "babelfish",
    "bs4",
    "cachetools",
    "certifi",
    "chardet",
    "charset_normalizer",
    "click_option_group",
    "cloudscraper",
    "cryptography",
    "dateutil",
    "deathbycaptcha",
    "deep_translator",
    "dns",
    "dogpile",
    "dynaconf",
    "emoji",
    "engineio",
    "enzyme",
    "fcache",
    "fese",
    "ffmpeg",
    "ffsubsync",
    "autosubsync",
    "filetype",
    "flask",
    "flask_compress",
    "flask_cors",
    "flask_migrate",
    "flask_restx",
    "flask_socketio",
    "flask_sqlalchemy",
    "ftfy",
    "guess_language",
    "guessit",
    "itsdangerous",
    "jwt",
    "json_tricks",
    "knowit",
    "lxml",
    "msgpack",
    "numpy",
    "PIL",
    "plexapi",
    "py7zr",
    "pycountry",
    "pymediainfo",
    "pysrt",
    "pysubs2",
    "python_anticaptcha",
    "rarfile",
    "requests",
    "retry",
    "semver",
    "signalrcore",
    "six",
    "sqlalchemy",
    "srt",
    "subliminal",
    "tld",
    "tomlkit",
    "tzlocal",
    "unidecode",
    "urllib3",
    "waitress",
    "webrtcvad",
    "werkzeug",
    "whichcraft",
    "yaml",
)

# Importing these loads numpy. On a CPU numpy cannot run on, that import ends the
# process with an illegal instruction rather than raising, so the probe must not
# do it there. They are checked through their installed metadata instead.
NUMPY_RUNTIME_IMPORTS = frozenset({"numpy", "ffsubsync", "autosubsync", "json_tricks"})

WINDOWS_RUNTIME_IMPORTS = (
    "win32api",
    "win32con",
)

RUNTIME_REQUIREMENTS = {
    "setuptools": ("setuptools", ">=84.2.1"),
    "aiohttp": ("aiohttp", ">=3.14.3"),
    "alembic": ("alembic", "==1.20.1"),
    "apprise": ("apprise", "==2.4.0"),
    "apscheduler": ("apscheduler", "==3.11.3"),
    "babelfish": ("babelfish", "==0.6.1"),
    "bs4": ("beautifulsoup4", "==4.15.0"),
    "cachetools": ("cachetools", ">=7.2.6"),
    "certifi": ("certifi", "==2026.10.18"),
    "chardet": ("chardet", "==7.7.0"),
    "charset_normalizer": ("charset-normalizer", "==3.5.3"),
    "click_option_group": ("click-option-group", ">=0.5.10"),
    "cloudscraper": ("cloudscraper", "<=1.2.71"),
    "cryptography": ("cryptography", ">=50.0.2"),
    "dateutil": ("python-dateutil", "==2.9.0.post0"),
    "deathbycaptcha": ("deathbycaptcha-official", "==4.7.1"),
    "deep_translator": ("deep-translator", "==1.11.4"),
    "dns": ("dnspython", "==2.9.2"),
    "dogpile": ("dogpile.cache", "==1.5.0"),
    "dynaconf": ("dynaconf", "==3.2.13"),
    "emoji": ("emoji", "==2.16.0"),
    "enzyme": ("enzyme", "==0.5.2"),
    "fcache": ("fcache", "==0.6.0"),
    "fese": ("fese", "==0.3.0"),
    "ffmpeg": ("ffmpeg-python", "==0.2.0"),
    "ffsubsync": ("ffsubsync", "==0.5.1"),
    "autosubsync": ("autosubsync", "==1.0.1"),
    "filetype": ("filetype", "==1.2.0"),
    "flask": ("Flask", "==3.1.3"),
    "flask_compress": ("Flask-Compress", "==1.26"),
    "flask_cors": ("flask-cors", "==6.0.5"),
    "flask_migrate": ("Flask-Migrate", "==4.1.0"),
    "flask_restx": ("flask-restx", "==1.3.2"),
    "flask_socketio": ("Flask-SocketIO", "==5.7.0"),
    "flask_sqlalchemy": ("flask_sqlalchemy", "==3.1.1"),
    "ftfy": ("ftfy", "==6.3.1"),
    "guess_language": ("guess_language-spirit", "==0.5.4"),
    "guessit": ("guessit", "==4.4.0"),
    "itsdangerous": ("itsdangerous", "==2.2.0"),
    "jwt": ("PyJWT", ">=2.15.1"),
    "json_tricks": ("json_tricks", "==3.17.3"),
    "knowit": ("knowit", "==0.7.0"),
    "lxml": ("lxml", ">=6.1.3"),
    "msgpack": (
        "msgpack",
        "==1.2.3",
    ),  # signalrcore over-pins ==1.1.2; we install signalrcore --no-deps
    "numpy": ("numpy", ">=2.5.4,<2.6.0"),
    "PIL": ("Pillow", ">=13.0.0"),
    "plexapi": ("plexapi", ">=4.18.3"),
    "py7zr": ("py7zr", "==1.1.3"),
    "pycountry": ("pycountry", "==26.2.16"),
    "pymediainfo": ("pymediainfo", "==7.0.1"),
    "pysrt": ("pysrt", "==1.1.2"),
    "pysubs2": ("pysubs2", "==1.9.1"),
    "python_anticaptcha": ("python-anticaptcha", "==2.0.0"),
    "rarfile": ("rarfile", "==4.5"),
    "requests": ("requests", "==2.34.2"),
    "retry": ("retry", "==0.9.2"),
    "semver": ("semver", "==3.1.3"),
    "signalrcore": ("signalrcore", "==1.0.2"),
    "six": ("six", "==1.17.0"),
    "sqlalchemy": ("sqlalchemy", "==2.1.4"),
    "srt": ("srt", "==3.5.3"),
    "subliminal": ("subliminal", "==2.7.1"),
    "tld": ("tld", "==0.13.2"),
    "tomlkit": ("tomlkit", ">=0.15.1"),
    "tzlocal": ("tzlocal", "==5.4.4"),
    "unidecode": ("unidecode", "==1.4.0"),
    "urllib3": ("urllib3", "==2.8.0"),
    "waitress": ("waitress", "==3.0.2"),
    "webrtcvad": ("webrtcvad-wheels", ">=2.0.14.post1"),
    "werkzeug": ("werkzeug", "==3.1.9"),
    "whichcraft": ("whichcraft", "==0.6.1"),
    "yaml": ("PyYAML", ">=6.0.3"),
}

WINDOWS_RUNTIME_REQUIREMENTS = {
    "win32api": ("pywin32", ">=312"),
    "win32con": ("pywin32", ">=312"),
}

# Native packages one feature needs and startup does not. They are never
# probed, so a missing one does not trigger an install, and when requirements
# are installed they go in after the required set, each on its own, and a
# failure is logged instead of stopping Bazarr+: a platform that cannot
# install them runs without that feature, which then reports itself
# unavailable.
OPTIONAL_RUNTIME_REQUIREMENTS = {
    # OCR of bitmap subtitle tracks. tesserocr needs cysignals 1.12.6
    # or later without saying so (see requirements.txt).
    "cysignals": ("cysignals", ">=1.12.6"),
    "tesserocr": ("tesserocr", "==2.13.0"),
}

REPO_ROOT = Path(__file__).resolve().parents[2]
FORBIDDEN_RUNTIME_ORIGINS = (REPO_ROOT / "custom_libs",)

UNVENDORED_RUNTIME_IMPORTS = {
    "signalrcore",
    "subliminal",
    "flask_compress",
    "py7zr",
    "deathbycaptcha",
    "python_anticaptcha",
    "click_option_group",
    "tomlkit",
    "msgpack",
    "yaml",
}


def is_virtualenv():
    base_prefix = getattr(sys, "base_prefix", None)
    real_prefix = getattr(sys, "real_prefix", None) or sys.prefix
    return base_prefix != real_prefix


def _satisfies_spec(installed_version, spec):
    # Keep startup and --no-update usable before dependencies are installed.
    try:
        from packaging.specifiers import SpecifierSet
        from packaging.version import InvalidVersion, Version
    except ModuleNotFoundError as error:
        if error.name not in ("packaging", "packaging.specifiers", "packaging.version"):
            raise
        try:
            from pip._vendor.packaging.specifiers import SpecifierSet
            from pip._vendor.packaging.version import InvalidVersion, Version
        except ModuleNotFoundError as error:
            if error.name not in (
                "pip",
                "pip._vendor",
                "pip._vendor.packaging",
                "pip._vendor.packaging.specifiers",
                "pip._vendor.packaging.version",
            ):
                raise
            logging.warning(
                "BAZARR cannot verify runtime versions because packaging and pip's parser are unavailable."
            )
            return False

    requirement = SpecifierSet(spec)
    try:
        installed = Version(installed_version)
    except InvalidVersion:
        return False
    # Already-installed prereleases remain eligible, but must satisfy the full
    # version bounds. Do not rely on packaging's changing prerelease defaults.
    return requirement.contains(installed, prereleases=True)


def _module_origin(module):
    spec = importlib.util.find_spec(module)
    if not spec or not spec.origin or spec.origin in ("built-in", "frozen"):
        return None
    return Path(spec.origin).resolve()


def _has_forbidden_origin(module):
    origin = _module_origin(module)
    if not origin:
        return False
    return any(origin.is_relative_to(path) for path in FORBIDDEN_RUNTIME_ORIGINS)


def _requirement_is_satisfied(distribution, spec):
    try:
        installed_version = metadata.version(distribution)
    except metadata.PackageNotFoundError:
        return False
    return _satisfies_spec(installed_version, spec)


def missing_runtime_requirements():
    missing = set()
    probes = list(RUNTIME_IMPORTS)
    requirements = dict(RUNTIME_REQUIREMENTS)
    if os.name == "nt":
        probes.extend(WINDOWS_RUNTIME_IMPORTS)
        requirements.update(WINDOWS_RUNTIME_REQUIREMENTS)

    numpy_importable = numpy_engines_usable()

    for module in probes:
        if module in NUMPY_RUNTIME_IMPORTS and not numpy_importable:
            requirement = requirements.get(module)
            if requirement and not _requirement_is_satisfied(*requirement):
                missing.add(module)
            continue

        try:
            importlib.import_module(module)
        except ImportError:
            missing.add(module)
            continue

        if module in UNVENDORED_RUNTIME_IMPORTS and _has_forbidden_origin(module):
            missing.add(module)
            continue

        requirement = requirements.get(module)
        if requirement and not _requirement_is_satisfied(*requirement):
            missing.add(module)

    return sorted(missing)


def _canonical_name(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def split_requirement_lines(text):
    """requirements.txt as (required lines, optional lines)."""
    optional_names = {
        _canonical_name(distribution)
        for distribution, _ in OPTIONAL_RUNTIME_REQUIREMENTS.values()
    }
    required, optional = [], []
    for line in text.splitlines():
        match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", line)
        if match and _canonical_name(match.group(1)) in optional_names:
            optional.append(line)
        else:
            required.append(line)
    return required, optional


def _requirements_file(lines):
    handle = tempfile.NamedTemporaryFile(
        "w",
        suffix=".txt",
        prefix="bazarr-requirements-",
        delete=False,
        encoding="utf-8",
    )
    with handle:
        handle.write("\n".join(lines) + "\n")
    return handle.name


def _install_optional_requirements(lines, base_command):
    for line in lines:
        path = _requirements_file([line])
        try:
            subprocess.check_output(
                base_command + ["-r", path], stderr=subprocess.STDOUT
            )
        except subprocess.CalledProcessError as error:
            logging.warning(
                "BAZARR could not install the optional requirement %s, so the feature that "
                "needs it stays unavailable on this system: %s",
                line.split(";", 1)[0].strip(),
                error.stdout,
            )
        finally:
            os.remove(path)


def install_requirements(missing_modules=None):
    if importlib.util.find_spec("pip") is None:
        logging.info(
            "BAZARR unable to install requirements because pip is not installed."
        )
        return False

    if os.path.expanduser("~") == "/":
        logging.info(
            "BAZARR unable to install requirements because the user has no home directory."
        )
        return False

    logging.info(
        "BAZARR installing requirements. Missing imports: %s",
        ", ".join(missing_modules or []),
    )

    requirements_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "requirements.txt"
    )
    with open(requirements_path, encoding="utf-8") as handle:
        required_lines, optional_lines = split_requirement_lines(handle.read())
    base_command = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--upgrade",
        "-qq",
        "--disable-pip-version-check",
    ]
    if not is_virtualenv():
        base_command.insert(4, "--user")
    required_path = _requirements_file(required_lines)
    pip_command = base_command + ["-r", required_path]

    # signalrcore is kept out of requirements.txt because its metadata hard-pins
    # the vulnerable msgpack==1.1.2 (GHSA-6v7p-g79w-8964), which the resolver
    # would force over our msgpack==1.2.1. Its only runtime dep is msgpack, so we
    # install it with --no-deps. Version comes from RUNTIME_REQUIREMENTS so there
    # is a single source of truth.
    sc_dist, sc_spec = RUNTIME_REQUIREMENTS["signalrcore"]
    signalrcore_command = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--upgrade",
        "-qq",
        "--disable-pip-version-check",
        "--no-deps",
        f"{sc_dist}{sc_spec}",
    ]
    if not is_virtualenv():
        signalrcore_command.insert(4, "--user")

    try:
        subprocess.check_output(pip_command, stderr=subprocess.STDOUT)
        subprocess.check_output(signalrcore_command, stderr=subprocess.STDOUT)
    except subprocess.CalledProcessError as e:
        logging.exception("BAZARR requirements.txt installation result: %s", e.stdout)
        os._exit(EXIT_REQUIREMENTS_ERROR)
    finally:
        os.remove(required_path)

    _install_optional_requirements(optional_lines, base_command)
    logging.info("BAZARR requirements installed.")
    return True


_RESTART_BOOL_FLAGS = (
    ("no_update", "--no-update"),
    ("debug", "--debug"),
    ("release_update", "--release-update"),
    ("dev", "--dev"),
    ("no_tasks", "--no-tasks"),
    ("no_signalr", "--no-signalr"),
    ("create_db_revision", "--create-db-revision"),
)


def _build_restart_argv(parsed_args=None):
    if parsed_args is None:
        from app.get_args import args as parsed_args

    entrypoint = str(Path(__file__).resolve().parents[1] / "main.py")
    argv = [sys.executable, entrypoint]

    config_dir = getattr(parsed_args, "config_dir", None)
    if config_dir:
        os.environ["BAZARR_CONFIG_DIR"] = os.path.realpath(str(config_dir))

    port = getattr(parsed_args, "port", None)
    if port is not None:
        port_num = int(port)
        if 1 <= port_num <= 65535:
            argv.extend(["--port", str(port_num)])

    no_update_env = os.environ.get("NO_UPDATE", "false").strip() == "true"
    for attr, flag in _RESTART_BOOL_FLAGS:
        if attr == "no_update" and no_update_env:
            continue
        if bool(getattr(parsed_args, attr, False)):
            argv.append(flag)

    return argv


def restart_after_requirements_install():
    restart_file = os.environ.get(ENV_RESTARTFILE)
    if restart_file:
        try:
            Path(restart_file).touch()
        except Exception:
            logging.exception(
                "BAZARR cannot create restart file after installing requirements."
            )
        else:
            os._exit(EXIT_NORMAL)

    os.execv(sys.executable, _build_restart_argv())


def ensure_requirements(no_update=False):
    if no_update:
        return False

    missing = missing_runtime_requirements()
    if not missing:
        return False

    if install_requirements(missing):
        restart_after_requirements_install()

    return True
