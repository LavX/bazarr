# coding=utf-8

import os
import hmac
import logging
import hashlib
import threading

from charset_normalizer import detect
from bs4 import UnicodeDammit

from app.config import settings


PBKDF2_ITERATIONS = 600_000

_verified_credentials = {}
_verified_credentials_lock = threading.Lock()
_dummy_password_hash = None
_dummy_password_hash_lock = threading.Lock()
_FALLBACK_CACHE_KEY = os.urandom(32)


def _to_bytes(value):
    return str(value).encode("utf-8", "surrogatepass")


def _get_dummy_password_hash():
    global _dummy_password_hash
    if _dummy_password_hash is None:
        with _dummy_password_hash_lock:
            if _dummy_password_hash is None:
                _dummy_password_hash = hash_password(os.urandom(16).hex())
    return _dummy_password_hash


def _credentials_cache_key():
    general = getattr(settings, "general", None)
    secret = getattr(general, "flask_secret_key", None) if general is not None else None
    if secret:
        return _to_bytes(secret)
    return _FALLBACK_CACHE_KEY


def _credentials_fingerprint(stored_username, user, pw, stored_hash):
    message = _to_bytes(
        "\0".join([str(stored_username), str(user), str(pw), str(stored_hash)])
    )
    return hmac.new(_credentials_cache_key(), message, hashlib.sha256).digest()


def _is_cached_credentials(stored_username, user, pw, stored_hash):
    fingerprint = _credentials_fingerprint(stored_username, user, pw, stored_hash)
    cache_key = (str(stored_username), str(stored_hash))
    with _verified_credentials_lock:
        cached = _verified_credentials.get(cache_key)
    return cached is not None and hmac.compare_digest(cached, fingerprint)


def _cache_verified_credentials(stored_username, user, pw, stored_hash):
    fingerprint = _credentials_fingerprint(stored_username, user, pw, stored_hash)
    cache_key = (str(stored_username), str(stored_hash))
    with _verified_credentials_lock:
        _verified_credentials.clear()
        _verified_credentials[cache_key] = fingerprint


def clear_verified_credentials_cache():
    """Drop any cached Basic/UI credential verification entry."""
    with _verified_credentials_lock:
        _verified_credentials.clear()


def hash_password(pw):
    salt = os.urandom(16)
    hashed = hashlib.pbkdf2_hmac(
        "sha256", f"{pw}".encode("utf-8"), salt, PBKDF2_ITERATIONS
    )
    return "pbkdf2:" + salt.hex() + ":" + hashed.hex()


def _is_legacy_md5(stored_hash):
    return not stored_hash.startswith("pbkdf2:")


def _verify_password(pw, stored_hash):
    if not stored_hash:
        # An empty stored hash authenticates nothing: the boot secret pass
        # withholds a credential that will not decrypt as an empty string,
        # and an empty auth.password must never turn into a login that
        # accepts the empty password.
        return False
    if stored_hash.startswith("pbkdf2:"):
        try:
            _, salt_hex, hash_hex = stored_hash.split(":", 2)
            salt = bytes.fromhex(salt_hex)
            expected = bytes.fromhex(hash_hex)
        except (ValueError, TypeError):
            logging.error(
                "Corrupted PBKDF2 password hash in config. Re-set your password in settings."
            )
            return False
        actual = hashlib.pbkdf2_hmac(
            "sha256", f"{pw}".encode("utf-8"), salt, PBKDF2_ITERATIONS
        )
        return hmac.compare_digest(actual, expected)
    else:
        legacy_digest = hashlib.md5(f"{pw}".encode("utf-8")).hexdigest()  # NOSONAR
        return hmac.compare_digest(legacy_digest, stored_hash)


def upgrade_password_hash(pw, expected_hash=None):
    """Store a PBKDF2 hash of `pw` in place of the legacy hash it was checked against.

    `expected_hash` is the stored hash the password was verified against. If the
    password was changed since, the stored hash is no longer that one and the
    upgrade stands down: it would otherwise write a hash of the OLD password over
    the new one. Returns whether it upgraded.
    """
    from discover.metadata import CONFIG_LOCK

    new_hash = hash_password(pw)
    with CONFIG_LOCK:
        old_hash = settings.auth.password
        if old_hash:
            if expected_hash is not None and old_hash != expected_hash:
                logging.info(
                    "Password hash upgrade skipped: the password changed since it was checked"
                )
                return False
            settings.auth.password = new_hash
            try:
                from app.config import write_config

                write_config()
                clear_verified_credentials_cache()
                logging.info("Upgraded password hash from MD5 to PBKDF2-SHA256")
            except Exception:
                settings.auth.password = old_hash
                logging.exception(
                    "Failed to persist password hash upgrade, reverted to previous hash"
                )
                raise
            return True

    # Post-import: credentials live in the users table while settings.auth.password is blank.
    from app.auth.store import upgrade_bootstrap_password_hash

    upgraded = upgrade_bootstrap_password_hash(new_hash, expected_hash=expected_hash)
    if upgraded:
        clear_verified_credentials_cache()
        logging.info("Upgraded password hash from MD5 to PBKDF2-SHA256")
    else:
        logging.info(
            "Password hash upgrade skipped: the password changed since it was checked"
        )
    return upgraded


def read_stored_login():
    """The stored (username, password hash) pair a sign-in is checked against."""
    if settings.auth.username or settings.auth.password:
        return settings.auth.username, settings.auth.password
    from app.auth.store import bootstrap_login

    return bootstrap_login()


def check_credentials(user, pw, request, log_success=True, stored=None, use_cache=True):
    """True when `user` and `pw` match the stored login.

    `stored` is a (username, password hash) pair read earlier. A sign-in passes
    the pair it took together with the session generation, so what is checked is
    exactly the login that generation belongs to. Without it the live settings
    are read.
    """
    ip_addr = request.remote_addr
    username, password = stored if stored is not None else read_stored_login()
    stored_username = str(username or "")
    stored_hash = str(password or "")

    if not stored_username or user is None or pw is None:
        logging.info(f"Failed authentication from {ip_addr} for user {user}")  # noqa: G004
        return False

    user_matches = hmac.compare_digest(_to_bytes(user), _to_bytes(stored_username))
    if (
        use_cache
        and user_matches
        and stored_hash
        and _is_cached_credentials(stored_username, user, pw, stored_hash)
    ):
        if log_success:
            logging.info(f"Successful authentication from {ip_addr} for user {user}")  # noqa: G004
        return True

    if user_matches:
        valid = _verify_password(pw, stored_hash)
        if not stored_hash or _is_legacy_md5(stored_hash):
            # Legacy MD5 or empty-hash checks are fast; run dummy PBKDF2 work so
            # response timing does not distinguish valid usernames or hash types.
            _verify_password(pw, _get_dummy_password_hash())
    else:
        _verify_password(pw, _get_dummy_password_hash())
        valid = False

    if valid:
        if stored_hash:
            _cache_verified_credentials(stored_username, user, pw, stored_hash)
        if log_success:
            logging.info(f"Successful authentication from {ip_addr} for user {user}")  # noqa: G004
        return True

    logging.info(f"Failed authentication from {ip_addr} for user {user}")  # noqa: G004
    return False


def needs_password_upgrade():
    _, password = read_stored_login()
    return bool(password) and _is_legacy_md5(password)


def get_subtitle_destination_folder():
    fld_custom = (
        str(settings.general.subfolder_custom).strip()
        if (
            settings.general.subfolder_custom
            and settings.general.subfolder != "current"
        )
        else None
    )
    return fld_custom


def get_target_folder(file_path, create=True, *, destination_setting=None):
    if destination_setting is None:
        subfolder = settings.general.subfolder
        fld_custom = (
            str(settings.general.subfolder_custom).strip()
            if settings.general.subfolder_custom
            else None
        )
    else:
        subfolder, fld_custom = destination_setting

    if subfolder != "current" and fld_custom:
        # specific subFolder requested, create it if it doesn't exist
        # (create=False for read-only callers that only need the location)
        fld_base = os.path.split(file_path)[0]

        if subfolder == "absolute":
            # absolute folder
            fld = fld_custom
        elif subfolder == "relative":
            fld = os.path.join(fld_base, fld_custom)
        else:
            fld = None

        fld = force_unicode(fld)

        if create and not os.path.isdir(fld):
            try:
                os.makedirs(fld)
            except Exception:
                logging.error(
                    f"BAZARR is unable to create directory to save subtitles: {fld}"  # noqa: G004
                )
                fld = None
    else:
        fld = None

    return fld


def force_unicode(s):
    """
    Ensure a string is unicode, not encoded; used for enforcing file paths to be unicode upon saving a subtitle,
    to prevent encoding issues when saving a subtitle to a non-ascii path.
    :param s: string
    :return: unicode string
    """
    if not isinstance(s, str):
        try:
            s = s.decode("utf-8")
        except UnicodeDecodeError:
            t = detect(s)["encoding"]
            try:
                s = s.decode(t)
            except UnicodeDecodeError:
                s = UnicodeDammit(s).unicode_markup
    return s
