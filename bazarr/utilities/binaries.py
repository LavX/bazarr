# coding=utf-8

import ipaddress
import os
import platform
import logging
import urllib.parse
import requests
import json
import hashlib
import hmac
import stat

from whichcraft import which
from dogpile.cache import make_region

from utilities.locked_lru import LockedLRU

# Bounded thread-safe LRU + 1h TTL. Only used to memoise md5() and
# get_binaries_from_json() results across a few binary paths. In practice
# there are at most ~4 entries (ffmpeg, ffprobe, mediainfo, the JSON blob);
# maxsize=8 communicates that intent, with headroom for platform variants.
# The 1h TTL rotates the md5 cache often enough to pick up auto-updated
# ffmpeg/ffprobe binaries within a reasonable window. LockedLRU is used
# instead of bare LRUCache because get_binary() can be invoked from
# concurrent request threads via the video analyzer.
region = make_region().configure(
    "dogpile.cache.memory",
    arguments={"cache_dict": LockedLRU(maxsize=8)},
    expiration_time=3600,
)


class BinaryNotFound(Exception):
    pass


_ALLOWED_BINARY_HOST_MAP = {
    "github.com": "https://github.com/",
    "raw.githubusercontent.com": "https://raw.githubusercontent.com/",
    "objects.githubusercontent.com": "https://objects.githubusercontent.com/",
    "release-assets.githubusercontent.com": "https://release-assets.githubusercontent.com/",
    "github-releases.githubusercontent.com": "https://github-releases.githubusercontent.com/",
}
_ALLOWED_BINARY_HOSTS = frozenset(_ALLOWED_BINARY_HOST_MAP)
_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_MAX_DOWNLOAD_REDIRECTS = 5


def _parse_verified_binary_url(url):
    """Validate and split a binary download URL into (allowed_host, safe_path, query)."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Binary download URL must be a non-empty string")
    cleaned = url.strip()
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme.lower() != "https":
        raise ValueError(
            f"Binary download URL must use https:// (got {parsed.scheme or 'none'})"
        )
    if parsed.username or parsed.password:
        raise ValueError("Binary download URL must not contain embedded credentials")
    if parsed.port not in (None, 443):
        raise ValueError(
            f"Binary download URL must use standard HTTPS port (got {parsed.port})"
        )
    hostname = (parsed.hostname or "").rstrip(".").lower()
    if not hostname:
        raise ValueError("Binary download URL must include a valid hostname")
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        raise ValueError(
            f"Binary download URL must not target an IP address ({hostname})"
        )
    if hostname not in _ALLOWED_BINARY_HOST_MAP:
        raise ValueError(
            f"Binary download URL host {hostname!r} is not a trusted GitHub host"
        )
    segments = [seg for seg in parsed.path.lstrip("/").split("/") if seg]
    if any(seg in (".", "..") for seg in segments):
        raise ValueError("Binary download URL path must not contain traversal segments")
    safe_path = "/".join(urllib.parse.quote(seg, safe="-._~%") for seg in segments)
    return hostname, safe_path, parsed.query


def _build_verified_binary_url(hostname, safe_path, query):
    if hostname == "github.com":
        base = "https://github.com/"
    elif hostname == "raw.githubusercontent.com":
        base = "https://raw.githubusercontent.com/"
    elif hostname == "objects.githubusercontent.com":
        base = "https://objects.githubusercontent.com/"
    elif hostname == "release-assets.githubusercontent.com":
        base = "https://release-assets.githubusercontent.com/"
    elif hostname == "github-releases.githubusercontent.com":
        base = "https://github-releases.githubusercontent.com/"
    else:
        raise ValueError(
            f"Binary download URL host {hostname!r} is not a trusted GitHub host"
        )
    return f"{base}{safe_path}?{query}" if query else f"{base}{safe_path}"


def validate_binary_url(url):
    """Validate that a binary download URL uses HTTPS on a trusted GitHub host."""
    hostname, safe_path, query = _parse_verified_binary_url(url)
    return _build_verified_binary_url(hostname, safe_path, query)


def _fetch_binary_response(url, timeout=120):
    """Download a binary while validating the initial URL and every redirect hop."""
    hostname, safe_path, query = _parse_verified_binary_url(url)
    for _ in range(_MAX_DOWNLOAD_REDIRECTS + 1):
        target_url = _build_verified_binary_url(hostname, safe_path, query)
        response = requests.get(target_url, allow_redirects=False, timeout=timeout)
        if getattr(response, "status_code", None) in _REDIRECT_STATUS_CODES:
            headers = getattr(response, "headers", None) or {}
            location = headers.get("location") or headers.get("Location")
            if not location:
                raise ValueError("Binary download redirect missing Location header")
            hostname, safe_path, query = _parse_verified_binary_url(
                urllib.parse.urljoin(target_url, location)
            )
            continue
        if callable(getattr(response, "raise_for_status", None)):
            response.raise_for_status()
        return response
    raise ValueError("Too many redirects while downloading binary")


@region.cache_on_arguments()
def md5(fname):
    # binaries.json publishes MD5 checksums for vendored binaries.
    hash_md5 = hashlib.md5(usedforsecurity=False)  # NOSONAR
    with open(fname, "rb") as f:
        for chunk in iter(lambda: f.read(4096), b""):
            hash_md5.update(chunk)
    return hash_md5.hexdigest()


@region.cache_on_arguments()
def get_binaries_from_json():
    try:
        binaries_json_file = os.path.realpath(
            os.path.join(os.path.dirname(__file__), "binaries.json")
        )
        with open(binaries_json_file) as json_file:
            binaries_json = json.load(json_file)
    except OSError:
        logging.exception("BAZARR cannot access binaries.json")
        return []
    else:
        return binaries_json


def legacy_binaries_dir():
    """Where releases up to v2.6 downloaded to: `bin` beside the application.

    Still read so an upgrade keeps the binaries it already has instead of
    fetching them again. binaries.json lists ffmpeg and ffprobe, which is the
    whole of what this downloader manages; unrar and alass come from the image
    or from the operator's PATH and never pass through here. Never written any
    more.
    """
    return os.path.realpath(
        os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "bin")
    )


def binaries_dir():
    """Where a downloaded binary is written: `managed/bin` under the config dir.

    Not the application tree. The container image keeps /app owned by root so
    nothing running as the operator's PUID can rewrite the .py files the host
    imports on its next restart, and this downloader was the one runtime writer
    that forced the whole tree open.

    The configuration directory is not always reachable. The sports analysis
    worker calls get_binary() for its parser with an import hook that refuses
    `app` imports by design and an environment scrubbed down to PATH, so neither
    source of the path resolves there. That falls back to the old location,
    which is writable wherever it was writable before, and in the image it never
    arises: ffmpeg, ffprobe and mediainfo are installed by apt, so which() finds
    them and nothing is ever downloaded.
    """
    try:
        from app.get_args import args

        config_dir = args.config_dir
    except Exception:
        config_dir = os.environ.get("BAZARR_CONFIG_DIR", "").strip()

    if not config_dir:
        return legacy_binaries_dir()
    return os.path.realpath(os.path.join(config_dir, "managed", "bin"))


def get_binary(name):
    installed_exe = which(name)

    if installed_exe and os.path.isfile(installed_exe):
        logging.debug(f"BAZARR returning this binary: {installed_exe}")  # noqa: G004
        return installed_exe
    else:
        logging.debug("BAZARR binary not found in path, searching for it...")
        system = platform.system()
        machine = platform.machine()
        dir_name = name

        # deals with exceptions
        if platform.system() == "Windows":  # Windows
            machine = "i386"
            name = "%s.exe" % name
        elif platform.system() == "Darwin":  # MacOSX
            system = "MacOSX"
        if name in ["ffprobe", "ffprobe.exe"]:
            dir_name = "ffmpeg"

        exe_dir = os.path.abspath(
            os.path.join(binaries_dir(), system, machine, dir_name)
        )
        exe = os.path.abspath(os.path.join(exe_dir, name))
        legacy_exe = os.path.abspath(
            os.path.join(legacy_binaries_dir(), system, machine, dir_name, name)
        )

        binaries_json = get_binaries_from_json()
        binary = next(
            (
                item
                for item in binaries_json
                if item["system"] == system
                and item["machine"] == machine
                and item["directory"] == dir_name
                and item["name"] == name
            ),
            None,
        )
        if not binary:
            logging.debug("BAZARR binary not found in binaries.json")
            raise BinaryNotFound
        else:
            logging.debug(f"BAZARR found this in binaries.json: {binary}")  # noqa: G004

        for candidate in (exe, legacy_exe):
            if os.path.isfile(candidate) and md5(candidate) == binary["checksum"]:
                logging.debug(
                    f"BAZARR returning this existing and up-to-date binary: {candidate}"  # noqa: G004
                )
                return candidate

        try:
            validate_binary_url(binary["url"])
            logging.debug(f"BAZARR creating directory tree for {exe_dir}")  # noqa: G004
            os.makedirs(exe_dir, exist_ok=True)
            logging.debug(f"BAZARR downloading {name} from {binary['url']}")  # noqa: G004
            r = _fetch_binary_response(binary["url"])
            expected_checksum = str(binary.get("checksum") or "").strip().lower()
            actual_checksum = (
                hashlib.md5(r.content, usedforsecurity=False)
                .hexdigest()
                .lower()  # NOSONAR
            )
            if not expected_checksum or not hmac.compare_digest(
                actual_checksum, expected_checksum
            ):
                raise ValueError(
                    f"Checksum mismatch for downloaded binary {name}: "
                    f"expected {expected_checksum or '<missing>'}, got {actual_checksum}"
                )
            logging.debug(f"BAZARR saving {name} to {exe_dir}")  # noqa: G004
            with open(exe, "wb") as f:
                f.write(r.content)
            if system != "Windows":
                logging.debug(f"BAZARR adding execute permission on {exe}")  # noqa: G004
                st = os.stat(exe)
                os.chmod(exe, st.st_mode | stat.S_IEXEC)
        except Exception:
            logging.exception(f"BAZARR unable to download {name} to {exe_dir}")  # noqa: G004
            raise BinaryNotFound
        else:
            logging.debug(f"BAZARR returning this new binary: {exe}")  # noqa: G004
            return exe
