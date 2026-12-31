# coding=utf-8
"""The 404 guard shared by every route of the translation runtime's API.

While the runtime tables are missing, a route answers 404 as if it did not exist.
It goes outside ``authenticate``, so an unauthenticated caller sees the same 404
and learns nothing.

Every route of every namespace in this package uses it:

    @runtime_v2_only
    @authenticate
    def get(self): ...
"""

from functools import wraps

from werkzeug.exceptions import NotFound


def runtime_v2_only(method):
    """Answer 404 unless the translation runtime tables exist."""

    @wraps(method)
    def wrapper(*args, **kwargs):
        from subtitles.tools.translate import runtime

        if not runtime.runtime_v2_enabled():
            raise NotFound()
        return method(*args, **kwargs)

    return wrapper
