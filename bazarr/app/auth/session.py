# coding=utf-8

"""The single source of truth for "is this browser session signed in?".

Every form-auth gate asks this function. It exists because the two gates used
to ask the question differently: one tested whether the session carried a
`logged_in` key, the other tested the key's value, and a failed login wrote the
key with the value False. A visitor who submitted one wrong password therefore
held a cookie that satisfied the weaker gate, which fronted the log download,
the backup download (config.yaml plus the database) and both cover-image
proxies. Two gates, one question, one answer.

The value is compared against True identity, not truthiness, so a future
refactor that stores something else under the key cannot quietly re-open the
hole.
"""

import time

from flask import session

SESSION_KEY = "logged_in"

# How long a password confirmation stays live: ten minutes, so one
# confirmation covers a handful of installs without staying open all day.
PASSWORD_CONFIRM_WINDOW = 600

# The session key holding the moment the confirmation lapses.
PASSWORD_CONFIRM_KEY = "password_confirmed_until"


def is_session_authenticated():
    """True only for a session established by a successful login.

    A session also has to belong to the current generation (see
    app.auth.generation): a cookie signed before the last logout, password
    change or auth-type change is a valid signature on a revoked session.
    """
    from .generation import session_generation_is_current

    return session.get(SESSION_KEY) is True and session_generation_is_current()


def establish_session(generation):
    """Mark the current session as signed in under `generation`. True if it holds.

    `generation` is the number read before the credentials were checked (see
    app.auth.generation.between_saves). False means it moved while they were
    checked, so the session carries a dead number and is not signed in: the
    caller checks the credentials again against the settings as they are now.

    Every other key is dropped first. Releases before this one parked the
    admin's plaintext password in the session under _pw_for_upgrade, and that
    cookie is still in browsers: without clearing, the next login would re-sign
    it and hand it back with a fresh expiry, so the hole this module exists to
    close would outlive the fix. Clearing on login is the right default anyway,
    since nothing in a pre-login session deserves to survive authentication.

    Marking it permanent is what gives the cookie a browser-side expiry, and
    Flask re-issues it on each request, so the window is an idle timeout rather
    than an absolute cap: a browser in daily use stays signed in, one left
    alone for the configured number of days does not. Flask applies the same
    lifetime as a signature max age either way, so this is about the browser
    discarding the cookie, not about the server starting to honour it.
    """
    from .generation import stamp_session

    session.clear()
    session.permanent = True
    session[SESSION_KEY] = True
    if stamp_session(generation):
        return True
    session.pop(SESSION_KEY, None)
    return False


def clear_authentication():
    """Drop the signed-in mark, leaving the rest of the session alone.

    Used after a rejected login, which must remove the key rather than set it
    to False: a stored False is a value some other gate may one day read as
    "present, therefore fine". Logout is a different operation and clears the
    whole session, so it does not call this.
    """
    session.pop(SESSION_KEY, None)


def mark_password_confirmed(window=PASSWORD_CONFIRM_WINDOW):
    """Remember that this session just proved the password, for `window` seconds.

    Only the confirm endpoint sets this, after it verified the password, and a
    fresh login clears the whole session, so a confirmation never survives into
    a session that did not sign in. The value is the moment the confirmation
    lapses, compared against the clock on each gated request.
    """
    session[PASSWORD_CONFIRM_KEY] = time.time() + window


def password_is_confirmed():
    """True while this session's password confirmation is still in its window."""
    from .generation import session_generation_is_current

    until = session.get(PASSWORD_CONFIRM_KEY)
    return (
        isinstance(until, (int, float))
        and until > time.time()
        and session_generation_is_current()
    )
