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
SESSION_USER_ID_KEY = "uid"
SESSION_AUTH_EPOCH_KEY = "auth_epoch"

# How long a password confirmation stays live: ten minutes, so one
# confirmation covers a handful of installs without staying open all day.
PASSWORD_CONFIRM_WINDOW = 600

# The session key holding the moment the confirmation lapses.
PASSWORD_CONFIRM_KEY = "password_confirmed_until"


def session_user_id():
    """Return the signed-in user's integer id from the session cookie, or None."""
    value = session.get(SESSION_USER_ID_KEY)
    if type(value) is int and value > 0:
        return value
    return None


def session_auth_epoch():
    """Return the signed-in user's integer auth_epoch from the session cookie, or None."""
    value = session.get(SESSION_AUTH_EPOCH_KEY)
    if type(value) is int and value >= 1:
        return value
    return None


def is_session_authenticated():
    """True only for a session established by a successful login.

    A session also has to belong to the current generation (see
    app.auth.generation): a cookie signed before the last logout, password
    change or auth-type change is a valid signature on a revoked session.
    When the cookie carries a per-user ``uid``, that user must still be enabled
    and its ``auth_epoch`` must still match the cookie's stamped epoch.
    """
    from .generation import session_generation_is_current

    if session.get(SESSION_KEY) is not True or not session_generation_is_current():
        return False

    if SESSION_USER_ID_KEY in session:
        uid = session_user_id()
        epoch = session_auth_epoch()
        if uid is None or epoch is None:
            return False
        from .store import resolve_user_id

        principal = resolve_user_id(uid, via="session")
        if principal is None or principal.auth_epoch != epoch:
            return False
    return True


def establish_session(generation, *, user_id=None, auth_epoch=None):
    """Mark the current session as signed in under `generation`. True if it holds.

    `generation` is the number read before the credentials were checked (see
    app.auth.generation.between_saves). False means it moved while they were
    checked, so the session carries a dead number and is not signed in: the
    caller checks the credentials again against the settings as they are now.
    """
    from .generation import stamp_session

    session.clear()
    session.permanent = True
    session[SESSION_KEY] = True
    if user_id is not None and int(user_id) > 0:
        session[SESSION_USER_ID_KEY] = int(user_id)
    if auth_epoch is not None and int(auth_epoch) >= 1:
        session[SESSION_AUTH_EPOCH_KEY] = int(auth_epoch)
    if stamp_session(generation):
        return True
    session.pop(SESSION_KEY, None)
    session.pop(SESSION_USER_ID_KEY, None)
    session.pop(SESSION_AUTH_EPOCH_KEY, None)
    return False


def clear_authentication():
    """Drop the signed-in mark, leaving the rest of the session alone.

    Used after a rejected login, which must remove the key rather than set it
    to False: a stored False is a value some other gate may one day read as
    "present, therefore fine". Logout is a different operation and clears the
    whole session, so it does not call this.
    """
    session.pop(SESSION_KEY, None)
    session.pop(SESSION_USER_ID_KEY, None)
    session.pop(SESSION_AUTH_EPOCH_KEY, None)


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
    if not (
        isinstance(until, (int, float))
        and until > time.time()
        and session_generation_is_current()
    ):
        return False
    if SESSION_USER_ID_KEY in session:
        uid = session_user_id()
        epoch = session_auth_epoch()
        if uid is None or epoch is None:
            return False
        from .store import resolve_user_id

        principal = resolve_user_id(uid, via="session")
        if principal is None or principal.auth_epoch != epoch:
            return False
    return True
