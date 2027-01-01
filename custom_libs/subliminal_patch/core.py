# coding=utf-8
import six
import json
import re
import os
import logging
import datetime
import socket
import contextvars
import threading
import traceback
import weakref
import time
import operator
import unicodedata
import rarfile
import requests

from contextlib import nullcontext
from dataclasses import dataclass, field
from functools import partial
from os import scandir
from collections import defaultdict
from bs4 import UnicodeDammit
from babelfish import Language as BabelfishLanguage, LanguageReverseError
from guessit import guessit
from guessit.api import GuessitException
from guessit.jsonutils import GuessitEncoder
from subliminal import refiner_manager
from concurrent.futures import as_completed

from .episode_gate import episode_mismatch_reason
from .extensions import provider_registry
from .exceptions import (APIThrottled, ForbiddenError, IPAddressBlocked, MustGetBlacklisted,
                         SearchLimitReached, SubtitleCandidateRejected, TooManyRequests)
from .score import compute_score, MAX_SCORES
from subliminal.exceptions import DownloadLimitExceeded, GuessingError
from subliminal.video import VIDEO_EXTENSIONS, Video, Episode, Movie
from subliminal.core import ProviderPool, ThreadPoolExecutor, check_video

try:
    from subliminal.core import is_windows_special_path
except ImportError:
    is_windows_special_path = False

from subliminal_patch.hashes import hash_napiprojekt, hash_opensubtitles, hash_shooter, hash_thesubdb
from subzero.language import (
    Language,
    ENDSWITH_LANGUAGECODE_RE,
    FULL_LANGUAGE_LIST,
    REGIONAL_LANGUAGE_ALIASES,
    is_m49_language_tag,
    m49_basename,
)

logger = logging.getLogger(__name__)

# may be absolute or relative paths; set to selected options
CUSTOM_PATHS = []
INCLUDE_EXOTIC_SUBS = True

DOWNLOAD_TRIES = 3
DOWNLOAD_RETRY_SLEEP = 6

# fixme: this may be overkill
REMOVE_CRAP_FROM_FILENAME = re.compile(r"(?i)(?:([\s_-]+(?:obfuscated|scrambled|nzbgeek|chamele0n|buymore|xpost|postbot"
                                       r"|asrequested)(?:\[.+\])?)|([\s_-]\w{2,})(\[.+\]))(?=\.\w+$|$)")

SUBTITLE_EXTENSIONS = ('.srt', '.sub', '.smi', '.txt', '.ssa', '.ass', '.mpl', '.vtt')
EXTERNAL_SUBTITLE_MODIFIERS = ('forced', 'normal', 'default', 'embedded', 'embedded-forced', 'custom', 'hi', 'cc', 'sdh')

_POOL_LIFETIME = datetime.timedelta(hours=12)

HI_REGEX_WITHOUT_PARENTHESIS = re.compile(r'[*¶♫♪].{3,}[*¶♫♪]|[\[\{].{3,}[\]\}](?<!{\\an\d})')
HI_REGEX_WITH_PARENTHESIS = re.compile(r'[*¶♫♪].{3,}[*¶♫♪]|[\[\(\{].{3,}[\]\)\}](?<!{\\an\d})')

HI_REGEX_PARENTHESIS_EXCLUDED_LANGUAGES = ['ara']


@dataclass(frozen=True)
class ProviderSearchResult:
    """Opt-in search outcome. No exception messages or provider credentials."""
    provider: str
    subtitles: list = field(default_factory=list)
    status: str = "empty"
    reason: str | None = None
    retry_after: float | None = None


def provider_search_failure(provider, error):
    from subliminal.exceptions import AuthenticationError, ConfigurationError, ServiceUnavailable

    # Worker envelopes retain provider exception names even when the legacy
    # transport deliberately leaves the exception as a generic WorkerError.
    remote_type = (getattr(error, "remote_class_name", None)
                   if getattr(error, "code", None) == "provider" else None)
    if isinstance(error, AuthenticationError):
        status = "authentication_required"
    elif isinstance(error, ConfigurationError):
        status = "setup_required"
    elif isinstance(error, (APIThrottled, TooManyRequests, DownloadLimitExceeded)):
        status = "cooldown"
    elif (isinstance(error, (requests.exceptions.Timeout, TimeoutError))
          or getattr(error, "code", None) == "timeout"
          or remote_type in ("Timeout", "ConnectTimeout", "ReadTimeout", "TimeoutError")):
        status = "timeout"
    elif (isinstance(error, (requests.exceptions.ConnectionError, ServiceUnavailable, ConnectionError))
          or remote_type in ("ConnectionError", "URLError")):
        status = "unreachable"
    else:
        status = "error"
    # Keep diagnostics useful without logging provider messages or URLs,
    # which may contain credentials. Worker classes are untrusted strings.
    error_type = remote_type or type(error).__name__
    if not isinstance(error_type, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", error_type):
        error_type = "UnknownError"
    reason = status
    if error_type == "CloudflareBlockedError":
        status, reason = "unreachable", "automated_requests_blocked"
    logging.getLogger("provider_search").info("Provider search outcome: provider=%s status=%s exception=%s",
                   provider, status, error_type)
    retry_after = getattr(error, "retry_after", None)
    try:
        retry_after = max(1, min(86400, float(retry_after))) if retry_after is not None else None
    except (TypeError, ValueError):
        retry_after = None
    return ProviderSearchResult(provider, status=status, reason=reason, retry_after=retry_after)


# Expected, named provider conditions: a site rationing, refusing or timing
# out service, each of which already earns a backoff in
# app.get_providers.provider_throttle_map. A failure of one of these shapes is
# routine operation rather than a defect, so the handlers log nothing of their
# own for it and the one line is written where the backoff is decided. The
# list is explicit, class names only: everything else, ParseResponseError
# included, keeps its ERROR record and traceback, because a misclassified
# defect loses the traceback the log was keeping for whoever reads it next.
#
# The keys are the worker envelope's remote class names as well: a plugin's
# IPAddressBlocked, ForbiddenError or CloudflareBlockedError is not rebuilt
# into a host class, so it arrives as a WorkerError carrying the name, and
# classifier and backoff have to agree on the same failure.
_EXPECTED_FAILURE_WORDS = {
    "DownloadLimitExceeded": "download quota reached",
    "TooManyRequests": "rate limited",
    "RateLimited": "rate limited",
    "APIThrottled": "rate limited",
    "ServiceUnavailable": "service unavailable",
    "AuthenticationError": "authentication failed",
    "AuthenticationRequired": "authentication failed",
    "ConfigurationError": "configuration invalid",
    "IPAddressBlocked": "address blocked by the provider",
    "SearchLimitReached": "search limit reached",
    "ForbiddenError": "request refused by the provider",
    "CloudflareBlockedError": "automated access blocked",
    "URLError": "connection failure",
    "TimeoutError": "timed out",
    # The requests-style timeout names a plugin worker carries: the search
    # outcome and the backoff already read the same three names.
    "Timeout": "timed out",
    "ConnectTimeout": "timed out",
    "ReadTimeout": "timed out",
    # The remote name of the requests connection failure. The name match is
    # exact, so it cannot catch the built-in ConnectionError's siblings, which
    # carry names of their own; those keep their traceback.
    "ConnectionError": "connection failure",
    # The plugins raise PermissionError with a message of their own for a
    # refused login and never with an errno; see provider_failure_words, which
    # keeps the operating system's form of the class off this entry.
    "PermissionError": "access refused by the provider",
}


def provider_failure_words(error):
    """Words for a provider failure the pool treats as routine, or None.

    One classifier behind the search and download handlers, reading the
    worker envelope the same way provider_search_failure does, so the two
    paths cannot drift. None means the failure is unexpected: it keeps its
    ERROR record and traceback.
    """
    code = getattr(error, "code", None)
    if code == "timeout":
        # The host's own deadline fired; no request reached the provider.
        return "timed out"
    if isinstance(error, (requests.exceptions.Timeout, socket.timeout)):
        return "timed out"
    if isinstance(error, (requests.exceptions.ConnectionError, requests.exceptions.ProxyError,
                          requests.exceptions.SSLError)):
        # Only the requests classes: the built-in ConnectionError also covers
        # BrokenPipeError and its siblings, which Bazarr's own code can raise,
        # and classifying those as routine would cost them their traceback.
        return "connection failure"

    # A plugin's failure arrives as a WorkerError with the remote class name;
    # a built-in raises the class itself. The remote names are untrusted
    # strings, matched only against the fixed list above, never trusted as
    # classes. The built-ins raise the exact classes the backoff map keys on.
    name = getattr(error, "remote_class_name", None) if code == "provider" else type(error).__name__
    words = _EXPECTED_FAILURE_WORDS.get(name) if isinstance(name, str) else None
    if words is None:
        return None
    if name == "PermissionError":
        # A plugin raising its own PermissionError for a refused login never
        # sets an errno. The operating system raises the same class for a
        # file it could not touch and sets one, which the worker envelope
        # carries back: that form is a defect in the plugin, not a refusal
        # the site sent, so it stays loud.
        errno = getattr(error, "remote_errno", None) if code == "provider" else getattr(error, "errno", None)
        if errno is not None:
            return None
    return words


def _single_line(text):
    """Escape CR and LF so a plugin-supplied string cannot span log lines.

    With no exc_info there is no formatter between the record and the file,
    so an embedded newline in a plugin's class name or message would split
    the one line into several physical ones.
    """
    return str(text).replace("\r", "\\r").replace("\n", "\\n")


def _log_unexpected_provider_error(provider, error):
    """One ERROR record for a provider failure no expected shape matches.

    A plugin's unexpected exception carries its own traceback in the worker
    envelope: the host's would end in the transport for every plugin and
    every cause, so the record takes the plugin's instead, with no exc_info.
    The envelope is the error itself when it is the WorkerError, or the
    WorkerError a rebuilt class keeps as its __cause__. Everything else
    keeps the host traceback, through exc_info, exactly once.
    """
    envelope = error
    if getattr(error, "code", None) != "provider":
        cause = getattr(error, "__cause__", None)
        if getattr(cause, "code", None) == "provider":
            envelope = cause
    if getattr(envelope, "code", None) == "provider":
        remote_name = getattr(envelope, "remote_class_name", None)
        remote_name = remote_name if isinstance(remote_name, str) and remote_name else type(error).__name__
        remote_traceback = getattr(envelope, "remote_traceback", None)
        if remote_traceback is not None:
            logger.error('Unexpected error in provider %r: %s: %s. Plugin traceback: %r',
                         provider, _single_line(remote_name), _single_line(error), remote_traceback)
        else:
            logger.error('Unexpected error in provider %r: %s: %s',
                         provider, _single_line(remote_name), _single_line(error))
        return
    logger.exception('Unexpected error in provider %r', provider)


def parse_for_hi_regex(subtitle_text, alpha3_language):
    if alpha3_language in HI_REGEX_PARENTHESIS_EXCLUDED_LANGUAGES:
        return bool(re.search(HI_REGEX_WITHOUT_PARENTHESIS, subtitle_text))
    else:
        return bool(re.search(HI_REGEX_WITH_PARENTHESIS, subtitle_text))


def remove_crap_from_fn(fn):
    # in case of the second regex part, the legit release group name will be in group(2), if it's followed by [string]
    # otherwise replace fully, because the first part matched
    def repl(m):
        return m.group(2) if len(m.groups()) == 3 else ""

    return REMOVE_CRAP_FROM_FILENAME.sub(repl, fn)


def _nested_update(item, to_update):
    for k, v in to_update.items():
        if isinstance(v, dict):
            item[k] = _nested_update(item.get(k, {}), v)
        else:
            item[k] = v

    return item


class ConfigSnapshot(dict):
    """The configuration of every provider as it was read, stamped with the registry's ownership counts of that moment.

    A pool that is handed one skips the entries of a provider whose id changed hands between a plugin and a built-in
    since (a plugin detached while Bazarr+ runs gives its id back to the built-in it replaced): they are the old
    class's settings, read before the change and merged after it. Only a handover moves the stamp; a settings save does
    not, so the new settings of a built-in are never dropped. ``ownership`` is None when nothing stamped it, and then
    nothing is skipped.
    """

    ownership = None


class _ProviderConfigs(dict):
    def __init__(self, pool, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._pool = pool

    @staticmethod
    def _stale(name, items):
        stamp = getattr(items, 'ownership', None)
        if stamp is not None and provider_registry.ownership_generation(name) != stamp.get(name, 0):
            logger.debug('Not merging settings read before %s changed hands', name)
            return True
        return False

    def update(self, items):
        updated = set()
        for name, config in items.items():
            # Check ownership and write together. A restart can do network work,
            # so it runs after both locks have been released.
            with getattr(provider_registry, 'lock', nullcontext()), self._pool._store_lock:
                if self._stale(name, items):
                    continue
                current = self.get(name)
                restart = name in self._pool.providers and current is not None and current != config
                if restart:
                    cached = self._pool.initialized_providers.get(name)
                    current.update(config)
                    # Refuse an instance that started building with the old settings.
                    bump_provider_generation(name)
                else:
                    _nested_update(self, {name: config})
            if not restart:
                continue

            updated.add(name)
            logger.debug("Config changed. Restarting provider: %s", name)
            # Tear down before rebuilding: EmbeddedSubtitles removes a cache
            # directory its replacement needs to create, and a Hub proxy owns
            # a worker that dropping a reference cannot stop.
            # A handover or another settings save may already have replaced it.
            self._pool.retire_provider(name, accept=lambda instance: instance is cached)
            if self._stale(name, items):
                continue

            try:
                self._pool._build_and_install(name, lambda: self.get(name, {}))
            except Exception as error:
                # Nothing is installed. The next access retries initialization
                # with the current settings.
                self._pool._notify_throttle(name, error)

        if updated:
            logger.debug("Providers with config updates: %s", updated)
        else:
            logger.debug("No provider config updates")


class _Banlist:
    def __init__(self, must_not_contain, must_contain):
        self.must_not_contain = must_not_contain
        self.must_contain = must_contain

    def is_valid(self, subtitle):
        if subtitle.release_info is None:
            return True

        if any([x for x in self.must_not_contain
                if re.search(x, subtitle.release_info, flags=re.IGNORECASE) is not None]):
            logger.info("Skipping subtitle because release name contains prohibited string: %s", subtitle)
            return False
        if any([x for x in self.must_contain
                if re.search(x, subtitle.release_info, flags=re.IGNORECASE) is None]):
            logger.info("Skipping subtitle because release name does not contains required string: %s", subtitle)
            return False

        return True


class _Blacklist(list):
    def __init__(self, entries=(), *, catalog_aliases=()):
        super().__init__(entries)
        self._catalog_aliases = frozenset(catalog_aliases)

    def is_valid(self, provider, subtitle):
        key = str(provider), str(subtitle.id)
        blacklisted = key in self
        if not blacklisted and key in self._catalog_aliases and getattr(subtitle, "source_provider", None) == key[0]:
            allowed = getattr(subtitle, "_official_catalog_ids_allowed", None)
            blacklisted = callable(allowed) and allowed()
        if blacklisted:
            logger.debug("Blacklisted subtitle: %s", subtitle)

        return not blacklisted


class _LanguageEquals(list):
    """ An optional config field for the pool. It will treat a couple of languages as equal for
    list-subtitles operations. It's optional; its methods won't do anything if an empy list
    is set.

    Example usage: [(language_instance, language_instance), ...]"""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        for item in self:
            if len(item) != 2 or not any(isinstance(i, Language) for i in item):
                raise ValueError(f"Not a valid equal tuple: {item}")

    def translate(self, items: set):
        translated = items.copy()

        for equals in self:
            from_, to_ = equals
            if to_ in items:
                logger.debug("Translating %r -> %r", to_, from_)
                translated.add(from_)

        if translated == items:
            logger.debug("Nothing to translate found")

        return translated or items

    def check_set(self, items: set):
        """ Check a set of languages. For example, if the set is {Language('es')} and one of the
        equals of the instance is (Language('es'), Language('es', 'MX')), the set will now have
        to {Language('es'), Language('es', 'MX')}.

        It will return a copy of the original set to avoid messing up outside its scope.

        Note that hearing_impaired and forced language attributes are not yet tested.
        """
        to_add = []
        for equals in self:
            from_, to_ = equals
            if from_ in items:
                logger.debug("Adding %r to %s item(s) set", to_, len(items))
                to_add.append(to_)

        new_items = items.copy()
        new_items.update(to_add)
        logger.debug("New set: %s items", len(new_items))
        return new_items

    def _match_forced(self, language):
        unforced = Language.rebuild(language, forced=False)
        for from_, to_ in self:
            if not from_.forced and not to_.forced and from_ == unforced:
                return Language.rebuild(to_, forced=True)
        if not language.hi:
            return None
        base = Language.rebuild(language, forced=False, hi=False)
        for from_, to_ in self:
            if not from_.forced and not to_.forced and not from_.hi and not to_.hi and from_ == base:
                return Language.rebuild(to_, forced=True, hi=True)
        return None

    def update_subtitle(self, subtitle):
        for from_, to_ in self:
            if from_ == subtitle.language:
                logger.debug("Updating language for %r (to %r)", subtitle, to_)
                subtitle.language = to_
                return

        if isinstance(subtitle.language, Language) and subtitle.language.forced:
            updated = self._match_forced(subtitle.language)
            if updated is not None:
                logger.debug("Updating language for %r (to %r)", subtitle, updated)
                subtitle.language = updated


class ProviderExcludedError(KeyError):
    """A lookup named a provider the configuration currently excludes
    (discarded by this pool, disabled, or throttled). Distinct from a bare
    KeyError so callers can treat it as a quiet no-op: routing it through the
    generic error handlers would call throttle_callback, and an unmapped
    exception REPLACES an existing long backoff with the 10-minute default."""


class ProviderExcludedWhileQueuedError(ProviderExcludedError):
    """A request that waited for its turn on the provider's worker found the
    provider excluded once it got there. Handled like any exclusion."""


class ProviderItemExcludedError(ProviderExcludedError):
    """A provider cannot serve this item, but remains usable for others."""

    def __init__(self, provider, reason):
        super().__init__(provider)
        self.reason = reason


class ProviderBusyError(Exception):
    """A request that could not get its turn on the provider's worker within
    its own timeout. Deliberately not a ProviderExcludedError: an excluded
    provider is discarded for the pool, and a busy one is healthy, so this
    records no backoff and no discard."""


class ProviderRetiredError(Exception):
    """The provider instance was replaced (its environment was repaired) before
    the call reached its worker. Nothing was sent: the caller asks the pool for
    the current instance and calls that one. Never a provider failure, so it
    records no backoff and no discard."""


class ProviderCallInterruptedError(Exception):
    """The host refused or interrupted an operation across provider retirement."""


class ListingStopped(Exception):
    """A listing's stop check raised, so the listing ended without asking any more provider.

    ``original`` is what the check gave as its reason, for the caller to raise in its own terms. The
    check raises this to stop and returns to go on, so a provider's own error is never mistaken for it,
    and neither is an error the check hit while reading its answer.
    """

    def __init__(self, original):
        super().__init__(repr(original))
        self.original = original


#: How often a stoppable listing looks at its stop check while a provider's request is in flight.
LISTING_STOP_POLL_SECONDS = 0.2


def _outcome_recorded(provider):
    """Tell a provider the pool has recorded the outcome of its last call.

    A Provider Hub provider holds its next queued request until then; the
    built-in providers have nothing to do.
    """
    recorded = getattr(provider, "outcome_recorded", None)
    if recorded is not None:
        recorded()


def _source_kwargs(carrier):
    """The media source item a video or subtitle belongs to, as a throttle callback keyword. Passed only when
    there is one, so a callback that predates sources sees the call it always saw."""
    context = getattr(carrier, 'source_context', None)
    return {} if context is None else {'source_context': context}


_provider_attempt_observer = contextvars.ContextVar('provider_attempt_observer', default=None)


def _provider_owner(name, instance=None):
    if instance is not None and hasattr(instance, '_registry_owner'):
        return instance._registry_owner
    owner = getattr(provider_registry, 'owner', None)
    if owner is None:
        return None
    provider_class, generation = owner(name)
    return (type(instance) if instance is not None else provider_class), generation


def _matches_provider_owner(name, owner):
    return owner is None or provider_registry.owner(name) == owner


_UPSTREAM_LIMITS = (APIThrottled, TooManyRequests, DownloadLimitExceeded, SearchLimitReached,
                    IPAddressBlocked, ForbiddenError)
_UPSTREAM_LIMIT_NAMES = {cls.__name__ for cls in _UPSTREAM_LIMITS} | {"RateLimited", "CloudflareBlockedError"}


def owns_provider_backoff(registry, name, owner, error):
    if owner is None or registry.owner(name) == owner:
        return True
    # A catalog default and its built-in fallback still answer to the same upstream.
    remote = getattr(error, "remote_class_name", None) if getattr(error, "code", None) == "provider" else None
    retry_after = getattr(error, "retry_after", None)
    limit = (isinstance(error, _UPSTREAM_LIMITS)
             or (isinstance(error, requests.exceptions.HTTPError)
                 and getattr(error.response, "status_code", None) == 429)
             or (isinstance(remote, str) and remote in _UPSTREAM_LIMIT_NAMES)
             or (isinstance(retry_after, (int, float)) and retry_after > 0))
    return limit and registry.shares_backoff(name, owner)


def _adapt_throttle_callback(callback):
    """Negotiate the optional context once, without retrying callback failures.

    A callback written before the operation and announce keywords must keep
    working: the wrapper drops what the callback does not take, the same way
    it has always dropped sports_context. It also forwards only the keywords
    the caller actually passed, so a callback's own default survives a caller
    that omits one: forwarding an explicit None would override it.
    """
    import inspect
    from functools import wraps

    try:
        parameters = inspect.signature(callback).parameters
    except (TypeError, ValueError):
        parameters = {}
    if any(item.kind == inspect.Parameter.VAR_KEYWORD for item in parameters.values()):
        return callback

    unsupported = [name for name in ("sports_context", "source_context", "operation", "announce", "provider_owner")
                   if not (name in parameters
                           and parameters[name].kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                                         inspect.Parameter.KEYWORD_ONLY))]
    if not unsupported:
        return callback

    unset = object()

    @wraps(callback)
    def legacy(*args, sports_context=unset, source_context=unset, operation=unset, announce=unset,
               provider_owner=unset, **kwargs):
        for name, value in (("sports_context", sports_context), ("source_context", source_context),
                            ("operation", operation), ("announce", announce), ("provider_owner", provider_owner)):
            if value is not unset and name not in unsupported:
                kwargs[name] = value
        return callback(*args, **kwargs)
    return legacy


def _format_callback_failure(exc, error):
    """Render the traceback of exc and of the exceptions chained to it, with
    their types and raise sites but none of their messages or notes.

    exc was raised by a throttle callback that was handed error, and the
    callback may have copied error's text into its own message, a note, an
    exception group or a wrapping error (a database error quoting the row it
    failed to write, say). No message in the chain can be trusted to be free of
    it, so none is printed. The chain stops at error, which the pool's handlers
    log where they want it.
    """
    chain = []
    seen = set()
    link, connector = exc, None
    while link is not None and link is not error and id(link) not in seen:
        seen.add(id(link))
        chain.append((link, connector))
        if link.__cause__ is not None:
            link, connector = link.__cause__, "The above exception was the direct cause of the following exception:"
        elif not link.__suppress_context__:
            link, connector = link.__context__, "During handling of the above exception, another exception occurred:"
        else:
            link = None

    lines = []
    for link, connector in reversed(chain):
        lines.append("Traceback (most recent call last):\n")
        lines.extend(traceback.format_tb(link.__traceback__))
        exc_type = type(link)
        module = exc_type.__module__
        qualname = exc_type.__qualname__
        lines.append((qualname if module in ("builtins", "__main__") else f"{module}.{qualname}") + "\n")
        if connector:
            lines.append(f"\n{connector}\n\n")
    return "".join(lines)


def _hub_candidate_fails_forced_hi(subtitle, hearing_impaired):
    """Whether a forced hearing-impaired request must refuse this candidate.

    Under "force HI" a hub candidate is kept only when the worker flags it as
    hearing-impaired. Test the parsed flag, not the match set: scoring keeps
    worker-supplied matches, so a worker could list "hearing_impaired" there
    while reporting the subtitle as not hearing-impaired. Every download path,
    the Whisper fallback included, applies this one rule.
    """
    return (hearing_impaired == "force HI" and getattr(subtitle, "hub_proxy", False)
            and subtitle.hearing_impaired is not True)


# Verified standalone inputs for legacy providers. A provider can require a
# hash and still perform coordinate-based searches, as NapiProjekt does.
_UNLOCATED_EPISODE_FILE_SEARCH = frozenset(('embeddedsubtitles', 'whisperai'))
_UNLOCATED_EPISODE_HASH_SEARCH = {'shooter': 'shooter', 'napisy24': 'napisy24'}


def _accepts_unlocated_episode(provider, provider_class, video):
    if getattr(provider_class, 'hub_proxy', False):
        return False
    hash_key = _UNLOCATED_EPISODE_HASH_SEARCH.get(provider)
    if hash_key:
        return bool(video.hashes.get(hash_key))
    return provider in _UNLOCATED_EPISODE_FILE_SEARCH


def _language_forced_key(language):
    """Return ``(basename, forced)`` for subzero and plain babelfish languages."""
    return (
        getattr(language, "basename", str(language)),
        bool(getattr(language, "forced", False)),
    )


def _hub_candidate_fails_forced(subtitle, is_forced):
    """Whether a candidate fails strict forced-flag verification.

    For forced requests, Provider Hub candidates are kept only when both the
    parsed language carries ``forced=True`` and the worker explicitly reported
    ``forced: True`` (when ``_reported_forced`` is present). For non-forced
    requests, any candidate explicitly reported as forced is rejected.
    """
    if not is_forced:
        return getattr(subtitle, "_reported_forced", None) is True
    if not getattr(subtitle, "hub_proxy", False):
        return False
    if getattr(subtitle.language, "forced", False) is not True:
        return True
    return hasattr(subtitle, "_reported_forced") and subtitle._reported_forced is not True


def _subtitle_matches_requested_languages(subtitle, languages):
    """Return True if *subtitle* matches a requested ``(basename, forced)`` pair."""
    requested = {_language_forced_key(lang) for lang in languages}
    sub_key = _language_forced_key(subtitle.language)
    if sub_key not in requested:
        return False
    return not _hub_candidate_fails_forced(subtitle, sub_key[1])


def _hub_match_language(listed, lang, supported=None):
    """Return the provider-listed language variant used to check hub support for *lang*."""
    candidates = supported if supported is not None else listed
    if lang in candidates:
        return lang
    forced = bool(getattr(lang, "forced", False))
    hearing_impaired = bool(getattr(lang, "hi", False) or getattr(lang, "hearing_impaired", False))
    if forced and hearing_impaired:
        without_hi = Language.rebuild(lang, hi=False)
        if without_hi in candidates:
            return without_hi
        without_forced = Language.rebuild(lang, forced=False)
        if without_forced in candidates:
            return without_forced
        return Language.rebuild(lang, hi=False, forced=False)
    if forced:
        return Language.rebuild(lang, forced=False)
    if hearing_impaired:
        return Language.rebuild(lang, hi=False)
    return lang


def _hub_search_languages(provider_class, languages, supported=None):
    """Return the languages to match against a provider's declared language set.

    Hub manifests declare base language codes only, without hearing-impaired or forced variants,
    so a hearing-impaired or forced request never matches the languages a hub provider lists.
    For a hub provider, such a request is matched against its base language unless the provider
    explicitly lists that variant. Any other provider gets the same set back, and the caller's
    set is never changed.
    """

    if not getattr(provider_class, "hub_proxy", False):
        return languages

    listed = set(provider_class.languages)
    return {_hub_match_language(listed, lang, supported=supported) for lang in languages}


def _resolve_provider_request_languages(provider_class, use_languages, lang_equals):
    """Resolve the exact language set to send to *provider_class* for *use_languages*.

    Returns an empty set when the provider supports none of the requested languages.
    For Provider Hub providers, forced requests match against base manifest languages
    (including through *lang_equals*) while preserving ``forced=True`` on the request
    sent to the worker. Hearing-impaired requests continue to search as the base
    language unless the provider explicitly lists the hearing-impaired variant.
    """
    listed = set(provider_class.languages)
    supported = lang_equals.check_set(listed)

    if not getattr(provider_class, "hub_proxy", False):
        provider_languages = supported & use_languages
        if not provider_languages:
            return set()
        return lang_equals.translate(provider_languages) & listed

    to_request = set()
    for lang in use_languages:
        match_lang = _hub_match_language(listed, lang, supported=supported)
        if match_lang not in supported:
            continue
        translated = lang_equals.translate({match_lang}) & listed
        forced = bool(getattr(lang, "forced", False))
        for item in translated:
            if forced and not getattr(item, "forced", False):
                to_request.add(Language.rebuild(item, forced=True))
            else:
                to_request.add(item)
    return to_request


# Every pool that is alive, so a caller that replaces what a provider runs on
# (a repaired plugin environment) can reach the instances the pools have cached.
_LIVE_POOLS = weakref.WeakSet()
# Registration and the snapshot a retirement walks share this lock: a pool
# created while another thread retires would otherwise change the set under the
# iteration.
_LIVE_POOLS_LOCK = threading.Lock()


def live_provider_pools():
    """A list copy of the pools that are alive, taken under the registration lock."""
    with _LIVE_POOLS_LOCK:
        return list(_LIVE_POOLS)


def _register_live_pool(pool):
    with _LIVE_POOLS_LOCK:
        _LIVE_POOLS.add(pool)


# Bumped when what a provider name runs on is replaced. A pool that was building
# an instance while it happened sees the number change before it stores the
# instance, and builds again from the registry.
_PROVIDER_GENERATIONS = {}
_PROVIDER_GENERATIONS_LOCK = threading.Lock()


def provider_generation(name):
    with _PROVIDER_GENERATIONS_LOCK:
        return _PROVIDER_GENERATIONS.get(name, 0)


def bump_provider_generation(name):
    with _PROVIDER_GENERATIONS_LOCK:
        _PROVIDER_GENERATIONS[name] = _PROVIDER_GENERATIONS.get(name, 0) + 1


class SZProviderPool(ProviderPool):
    block_machine_translated = staticmethod(lambda: False)
    generated_providers = frozenset({"whisperai", "autotranslate"})

    @staticmethod
    def _dedupe_provider_names(providers):
        return list(dict.fromkeys(providers or []))

    def _should_block_machine_translated(self, subtitle):
        """Drop third-party provider machine translations when host blocking is on.

        User-owned generators/translators (whisperai, autotranslate) are always
        exempt so blocking third-party MT never affects Bazarr+ Translation.
        """
        if self.block_machine_translated is None:
            return False
        try:
            if self.block_machine_translated() is not True:
                return False
        except Exception:
            logger.exception("Machine-translated subtitle block hook failed")
            return False
        provider_name = getattr(subtitle, "provider_name", None)
        normalized = (
            provider_name.strip().lower() if isinstance(provider_name, str) else ""
        )
        if normalized in (self.generated_providers or ()):
            return False
        return getattr(subtitle, "machine_translated", False) is True

    def __init__(self, providers=None, provider_configs=None, blacklist=None, ban_list=None, throttle_callback=None,
                 pre_download_hook=None, post_download_hook=None, language_hook=None, language_equals=None,
                 adoption_gate=None, throttle_announce=None):
        #: Held while an instance is stored or detached, so a built instance is
        #: either seen by a detach that follows or checked against a replacement
        #: that came first.
        self._store_lock = threading.RLock()
        # Operation counts and pending cleanup for detached built-ins, by instance.
        self._active_built_in_calls = {}
        self._retiring_built_ins = defaultdict(set)
        self._built_in_retirement_ended = threading.Condition(self._store_lock)

        #: One lock per provider name, held while an instance of it is built, so
        #: two lookups that arrive together build one instance between them.
        self._build_locks = {}

        #: Name of providers to use
        self.providers = self._dedupe_provider_names(providers)

        #: Initialized providers
        self.initialized_providers = {}

        #: Discarded providers
        self.discarded_providers = set()

        self.blacklist = blacklist if isinstance(blacklist, _Blacklist) else _Blacklist(blacklist or [])

        #: Should be a dict of 2 lists of strings
        self.ban_list = _Banlist(**(ban_list or {'must_contain': [], 'must_not_contain': []}))

        self.lang_equals = _LanguageEquals(language_equals or [])

        self.throttle_callback = throttle_callback

        self.pre_download_hook = pre_download_hook
        self.post_download_hook = post_download_hook
        self.language_hook = language_hook

        self._born = time.time()

        self.provider_progress_callback = None

        #: Optional callable(name) -> bool consulted before __getitem__ adopts
        #: a provider the pool was not built with. None leaves adoption open to
        #: any registered provider (the historical behaviour).
        self.adoption_gate = adoption_gate

        #: Optional callable(name, error, operation=None) writing the one line
        #: for a backoff a download recorded across its retries, once the
        #: download stops. None announces nothing, the callback's no-op
        #: default: only a pool built without one (tests) goes without.
        self.throttle_announce = throttle_announce or (lambda name, error, operation=None: None)

        if not self.throttle_callback:
            # Mirrors the prod callback shape (see provider_throttle), which
            # Sports invokes with sports_context and the handlers with the
            # operation and announce keywords. The default is a no-op
            # returning nothing, so a pool without a real callback records no
            # backoff and has nothing to announce.
            self.throttle_callback = lambda x, y, ids=None, language=None, sports_context=None, \
                operation=None, announce=None, source_context=None: None

        self.throttle_callback = _adapt_throttle_callback(self.throttle_callback)

        #: Provider configuration
        self.provider_configs = _ProviderConfigs(self)
        self.provider_configs.update(provider_configs or {})

        # Last, so a retirement never walks a pool that is half built.
        _register_live_pool(self)

    def update(self, providers, provider_configs, blacklist, ban_list, language_equals=None):
        # Check if the pool was initialized enough hours ago
        self._check_lifetime()

        providers = self._dedupe_provider_names(providers)
        provider_names = set(providers)

        # Check if any new provider has been added
        updated = providers != self.providers or ban_list != self.ban_list
        removed_providers = set(self.providers) - provider_names

        # One step under the lock every discard takes, and the walk is over a
        # snapshot: a search thread discarding a provider meanwhile waits for it
        # instead of changing the set under the iteration.
        with self._store_lock:
            logger.debug("Discarded providers: %s | New providers: %s", self.discarded_providers, providers)
            self.discarded_providers.difference_update(provider_names)
            logger.debug("Updated discarded providers: %s", self.discarded_providers)
            removed_providers.update(tuple(self.discarded_providers))

        logger.debug("Removed providers: %s", removed_providers)

        self.providers = [provider for provider in providers if provider not in removed_providers]

        # Terminate and delete removed providers from instance
        for removed in removed_providers:
            logger.debug("Removing provider: %s", removed)
            try:
                del self[removed]
                # If the user has updated the providers but hasn't made any
                # subtitle searches yet, the removed provider won't be in the
                # self dictionary
            except KeyError:
                pass

        # self.provider_configs = provider_configs
        self.provider_configs.update(provider_configs)

        self.blacklist = blacklist if isinstance(blacklist, _Blacklist) else _Blacklist(blacklist or [])
        self.ban_list = _Banlist(**ban_list or {'must_contain': [], 'must_not_contain': []})
        self.lang_equals = _LanguageEquals(language_equals or [])

        return updated

    def _check_lifetime(self):
        # This method is used to avoid possible memory leaks
        if abs(self._born - time.time()) > _POOL_LIFETIME.seconds:
            logger.info("%s elapsed. Terminating providers", _POOL_LIFETIME)
            self._born = time.time()
            self.terminate()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.terminate()

    def adopt_provider(self, name, provider_configs=None):
        """Adopt an eligible member without initializing it or clearing discards."""
        if name not in self.providers:
            # A download can name a provider the pool was not built with, for
            # instance when the subtitle came from an earlier search and the
            # enabled-provider list has changed since. Adopt it when it is
            # registered, otherwise it is a genuine lookup error.
            #
            # self.providers is always an ordered list (see __init__ and
            # update(), both of which route through _dedupe_provider_names), so
            # appending keeps the configured priority order.
            #
            # Absence from self.providers is also how the pool encodes
            # discarded providers, and how update() encodes disabled or
            # throttled ones. Never resurrect a provider this pool discarded,
            # and let the adoption gate (the caller's enabled-and-not-throttled
            # check) veto names the configuration currently excludes.
            if name not in provider_registry:
                raise KeyError(name)
            if name in self.discarded_providers:
                raise ProviderExcludedError(name)
            if self.adoption_gate is not None and not self.adoption_gate(name):
                raise ProviderExcludedError(name)
            with getattr(provider_registry, 'lock', nullcontext()), self._store_lock:
                if name not in provider_registry:
                    raise KeyError(name)
                if name in self.discarded_providers:
                    raise ProviderExcludedError(name)
                if name in self.providers:
                    return
                if provider_configs is not None and not self.provider_configs._stale(name, provider_configs):
                    # Replace the complete configuration so removed options are
                    # dropped, while leaving initialization to the bounded search.
                    self.provider_configs[name] = dict(provider_configs.get(name, {}))
                self.providers.append(name)

    def __getitem__(self, name):
        self.adopt_provider(name)
        # Looked up under the lock a repair detaches under, and the instance
        # that was found (or just built) is returned itself: a detach that
        # follows never turns this call into a missing-key error.
        with self._store_lock:
            provider = self.initialized_providers.get(name)
        if provider is None:
            logger.info('Initializing provider %s', name)
            provider = self._build_and_install(name, lambda: self.provider_configs.get(name, {}))

        return provider

    def _call_current(self, name, provider, call, invoked=None):
        """Run ``call(provider)``; if the instance was replaced before the call
        reached its worker, run it on the current one instead (once).

        ``invoked`` receives each attempted instance and its registry ownership,
        so the caller can acknowledge the right worker and scope the outcome.
        """
        def attempt(instance):
            owner = _provider_owner(name, instance)
            if invoked is not None:
                invoked.append((instance, owner))
            observe = _provider_attempt_observer.get()
            if observe is not None:
                observe(name, owner)
            if getattr(instance, 'hub_proxy', False):
                return call(instance)

            token = id(instance)
            with self._store_lock:
                if self.initialized_providers.get(name) is not instance:
                    raise ProviderRetiredError(name)
                calls = self._active_built_in_calls
                calls[token] = calls.get(token, 0) + 1
            try:
                return call(instance)
            finally:
                terminate = False
                with self._store_lock:
                    calls[token] -= 1
                    if calls[token] == 0:
                        del calls[token]
                        terminate = token in self._retiring_built_ins.get(name, ())
                if terminate:
                    self._finish_built_in_retirement(name, instance)

        try:
            return attempt(provider)
        except ProviderRetiredError:
            pass
        try:
            return attempt(self[name])
        except ProviderRetiredError as error:
            raise ProviderBusyError(f"{name} was being replaced") from error

    def _discard_provider(self, name, provider_owner=None):
        """Discard a provider for this pool while its ownership still matches the failure."""
        registry_guard = provider_registry.lock if provider_owner is not None else nullcontext()
        with registry_guard, self._store_lock:
            if _matches_provider_owner(name, provider_owner):
                self.discarded_providers.add(name)

    def _build_lock(self, name):
        with self._store_lock:
            return self._build_locks.setdefault(name, threading.Lock())

    def _build_and_install(self, name, config):
        """Build an instance of the registered class and store it, or return the one already stored.

        Only one thread builds a given provider at a time. A thread that waited
        for the build finds the stored instance and returns it, so every caller
        ends up on the same instance and a later replacement retires the one
        every caller holds. If the provider was replaced while the instance was
        being built (a repaired environment), the instance belongs to the old
        class: it is dropped and a new one is built from the registry as it is
        now.
        """
        with self._build_lock(name):
            while True:
                with self._built_in_retirement_ended:
                    # Some built-ins delete a shared cache when terminated.
                    # Let the detached instance finish cleanup before building a replacement.
                    self._built_in_retirement_ended.wait_for(lambda: name not in self._retiring_built_ins)
                    stored = self.initialized_providers.get(name)
                if stored is not None:
                    return stored
                generation = provider_generation(name)
                # Looked up once. A plugin detached while Bazarr+ runs leaves the registry, and a name with no
                # class is excluded (the quiet answer), never a call on None.
                owner = _provider_owner(name)
                provider_class = owner[0] if owner is not None else provider_registry[name]
                if provider_class is None:
                    raise ProviderExcludedError(name)
                provider = provider_class(**config())
                provider._registry_owner = owner
                provider.initialize()
                if self._install_provider(name, provider, generation):
                    return provider
                logger.info('Provider %s was replaced while it was being initialized; building it again', name)
                try:
                    provider.terminate()
                except Exception:
                    logger.exception('Provider %r terminated unexpectedly', name)

    def _install_provider(self, name, provider, generation=None):
        """Store an instance this pool built, with the pool's admission check
        attached, so a provider rebuilt by a settings save is gated like the
        one it replaced. With ``generation``, nothing is stored when the
        provider was replaced since that number was read, or when another
        instance already holds the name (a cached instance is never
        overwritten); the answer says whether it was stored."""
        with self._store_lock:
            if generation is not None:
                if provider_generation(name) != generation or name in self.initialized_providers:
                    return False
            provider.admit = partial(self._admits, name)
            self.initialized_providers[name] = provider
            return True

    def _admits(self, name):
        """Whether this pool may call the provider now: not discarded here,
        and allowed by the adoption gate when one is set.

        Consulted just before every provider call, not only on adoption, since
        a provider can go on backoff after the search started. Never raises:
        a broken check lets the call through rather than skipping a working
        provider on every search.
        """
        try:
            if name in self.discarded_providers:
                return False
            return self.adoption_gate is None or bool(self.adoption_gate(name))
        except Exception:
            logger.warning('Admission check for provider %r failed, calling it anyway', name, exc_info=True)
            return True

    def _notify_throttle(self, name, error, *, provider_owner=None, **context):
        """Pass a provider failure to throttle_callback from an error handler.

        Returns what the callback returned: for the production callback,
        whether it recorded a backoff, which is what tells a download whether
        it has anything to announce at the end.

        A callback that raises is logged and otherwise ignored. Letting its
        exception out would replace the provider's own failure, so the search
        status, the backoff and the health record would all be derived from
        the wrong cause, and the handler's remaining bookkeeping (discarding
        the provider, dropping a torn-down instance) would be skipped. The
        call is never retried; see _adapt_throttle_callback.
        """
        if not owns_provider_backoff(provider_registry, name, provider_owner, error):
            logger.info('Provider %r reported %s after changing ownership', name, type(error).__name__)
            return False
        if provider_owner is not None:
            context['provider_owner'] = provider_owner
        try:
            return self.throttle_callback(name, error, **context)
        except Exception as callback_error:
            # Nothing was recorded through a callback that raised, so the
            # caller has nothing to announce either way.
            # Provider messages can carry URLs with credentials in them, so
            # the provider error is named by its type only.
            if callback_error is error:
                # The callback let the provider error itself out, so its
                # traceback would end in that message; log without it.
                logger.error('Throttle callback failed for provider %r by re-raising the %s it was recording',
                             name, type(error).__name__)
                return False
            # No exc_info: a formatter would print every message in the
            # callback's chain, and any of them can quote the provider error.
            logger.error('Throttle callback failed for provider %r while recording %s, messages left out:\n%s',
                         name, type(error).__name__, _format_callback_failure(callback_error, error).rstrip())
            return False

    def _announce_throttle(self, name, error, **context):
        """Write the one line for a backoff this download's attempts recorded.

        Runs in a finally path, so it is guarded like the throttle callback:
        letting its exception out would replace the download's own outcome.
        """
        try:
            self.throttle_announce(name, error, **context)
        except Exception:
            # No exc_info and no message, for the same reason as the callback
            # failure above: the announce's chain can quote the provider error.
            logger.error('Throttle announce failed for provider %r while naming the %s it recorded',
                         name, type(error).__name__)

    def forget_provider_config(self, name, config=None, *, preserve_discard=False):
        """Replace what this pool holds as the configuration of a provider with ``config`` (nothing, by default).

        The configs are merged into, never replaced, so a provider whose id was taken over by another class (a
        plugin detached while Bazarr+ runs gives its id back to the built-in it replaced) would otherwise keep the
        keys of the class that left. With ``config`` the new class is built from its own settings at once, without
        waiting for the next ``update``. A discard this pool recorded for the id is normally lifted.
        """
        with self._store_lock:
            self.provider_configs.pop(name, None)
            if config is not None:
                self.provider_configs[name] = dict(config)
            if not preserve_discard:
                self.discarded_providers.discard(name)

    def readmit_discarded(self):
        """Lift the discards of the providers the adoption gate admits again, and return their names.

        A discard is meant to last one run: the library pools lift it on the next ``update``. A pool that is
        never updated keeps it for its whole life instead, long after the backoff that came with it ran out.
        The gate decides, so a provider still serving out a backoff, disabled or withdrawn stays discarded;
        a gate that fails keeps the discard as well.
        """
        with self._store_lock:
            discarded = tuple(self.discarded_providers)
        readmitted = []
        for name in discarded:
            try:
                usable = self.adoption_gate is None or bool(self.adoption_gate(name))
            except Exception:
                logger.warning('Admission check for discarded provider %r failed, keeping it discarded', name,
                               exc_info=True)
                continue
            if not usable:
                continue
            with self._store_lock:
                if name in self.discarded_providers:
                    self.discarded_providers.discard(name)
                    readmitted.append(name)
        for name in readmitted:
            logger.info('Provider %r is no longer discarded: it is enabled and serves no backoff', name)
        return readmitted

    def retire_provider(self, name, accept=None):
        """Terminate an initialized provider without throttling its name.

        Teardown failures are logged rather than routed to throttle_callback:
        that takes the provider out of the rotation for the throttle interval,
        and the instance being discarded misbehaving on its way out is no
        reason to do that to the one replacing it.
        """
        provider = self.detach_provider(name, accept)
        if provider is not None:
            self._terminate_provider(name, provider)

    def retire_built_in(self, name):
        """Detach a built-in and terminate it once its admitted calls finish."""
        with self._store_lock:
            provider = self.detach_provider(name, lambda cached: not getattr(cached, 'hub_proxy', False))
            if provider is None:
                return
            token = id(provider)
            self._retiring_built_ins[name].add(token)
            if token in self._active_built_in_calls:
                return
        self._finish_built_in_retirement(name, provider)

    def _finish_built_in_retirement(self, name, provider):
        try:
            self._terminate_provider(name, provider)
        finally:
            with self._built_in_retirement_ended:
                pending = self._retiring_built_ins[name]
                pending.remove(id(provider))
                if not pending:
                    del self._retiring_built_ins[name]
                    self._built_in_retirement_ended.notify_all()

    @staticmethod
    def _terminate_provider(name, provider):
        try:
            logger.info('Terminating provider %s', name)
            provider.terminate()
        except Exception:
            logger.exception('Provider %r terminated unexpectedly', name)

    def detach_provider(self, name, accept=None):
        """Take an initialized provider out of the pool and hand it back, untouched.

        Unlike ``retire_provider`` nothing is terminated: the caller drains the
        instance, which may be serving a request. The pool builds a fresh one
        from the registry the next time the name is used. With ``accept``, the
        instance is detached only if ``accept(instance)`` is true: the check and
        the detach are one step under the lock a store takes, so an instance
        that is being stored is either seen here or refused by the generation
        it carries.
        """
        with self._store_lock:
            provider = self.initialized_providers.get(name)
            if provider is None or (accept is not None and not accept(provider)):
                return None
            del self.initialized_providers[name]
            # Marked in the same step, so a call that is already on its way to
            # this instance is refused rather than starting its worker.
            retire = getattr(provider, "retire", None)
            if retire is not None:
                retire()
            return provider

    def __delitem__(self, name):
        with self._store_lock:
            provider = self.initialized_providers.get(name)
        if provider is None:
            raise KeyError(name)

        try:
            logger.info('Terminating provider %s', name)
            provider.terminate()
        except (requests.Timeout, socket.timeout) as e:
            logger.error('Provider %r timed out, improperly terminated', name)
            self._notify_throttle(name, e)
        except Exception as e:
            logger.exception('Provider %r terminated unexpectedly', name)
            self._notify_throttle(name, e)
        finally:
            with self._store_lock:
                # Only the instance that was terminated: a replacement stored
                # in the meantime stays.
                if self.initialized_providers.get(name) is provider:
                    del self.initialized_providers[name]

    def list_subtitles_provider(self, provider, video, languages, detailed=False, discard_on_failure=False):
        """List subtitles with a single provider.

        The video and languages are checked against the provider.

        patch: add traceback info

        :param str provider: name of the provider.
        :param video: video to list subtitles for.
        :type video: :class:`~subliminal.video.Video`
        :param languages: languages to search for.
        :type languages: set of :class:`~babelfish.language.Language`
        :param bool discard_on_failure: discard the failed provider before
            acknowledging its outcome, so queued calls see the discard.
        :return: found subtitles.
        :rtype: list of :class:`~subliminal.subtitle.Subtitle` or None

        """
        observe = _provider_attempt_observer.get()
        if observe is not None:
            observe(provider, None)
        invoked = []

        def finish(subtitles=None, status="empty", reason=None):
            if detailed:
                return ProviderSearchResult(provider, subtitles or [], status, reason)
            return subtitles

        def failure_owner():
            return invoked[-1][1] if invoked else owner

        def discard():
            if discard_on_failure:
                self._discard_provider(provider, failure_owner())

        logger.debug("Languages requested: %r", languages)

        excluded_languages = self.language_hook(provider) if self.language_hook else None
        if excluded_languages is None:
            excluded_languages = set()

        # The class this search runs on, read once: every check below uses it, so a plugin detached while the
        # search is running is never looked up again and found missing half way through.
        owner = _provider_owner(provider)
        provider_class = owner[0] if owner is not None else provider_registry[provider]
        if provider_class is None:
            logger.info('Skipping provider %r: it is no longer registered', provider)
            discard()
            return finish(None, "skipped", "provider_excluded")

        # A source episode can be present without a single season/episode pair.
        # Providers that search from the file or its hash can still list results.
        if (isinstance(video, Episode) and getattr(video, 'source_context', None) is not None
                and (video.season is None or video.episode is None)
                and not _accepts_unlocated_episode(provider, provider_class, video)):
            logger.info('Skipping provider %r: source episode has no unique season and episode', provider)
            return finish([], "skipped", "unsupported_media")

        # check video validity
        if not provider_class.check(video):
            logger.info('Skipping provider %r: not a valid video', provider)
            return finish([], "skipped", "unsupported_media")

        # check whether we want to search this provider for the languages
        # Compare by alpha3 (and country/script when specified on the
        # exclusion) so that HI and forced variants like Language('eng',
        # hi=True) are correctly excluded when the base Language('eng') is
        # in the exclusion set. Language.__eq__ compares hi/forced flags,
        # so plain set subtraction misses variants.
        excluded_bases = set()
        for el in excluded_languages:
            excluded_bases.add((el.alpha3, el.country, el.script))
        use_languages = {
            lang for lang in languages
            if (lang.alpha3, lang.country, lang.script) not in excluded_bases
        }
        if not use_languages:
            logger.info('Skipping provider %r: no language to search for (excluded: %r, requested: %r)', provider,
                        excluded_languages, languages)
            return finish([], "skipped", "excluded_language")

        # check supported languages
        to_request = _resolve_provider_request_languages(provider_class, use_languages, self.lang_equals)
        if not to_request:
            logger.info('Skipping provider %r: no language to search for', provider)
            return finish([], "skipped", "unsupported_language")

        # list subtitles
        results = []

        logger.info('Listing subtitles with provider %r and languages %r', provider, to_request)

        if self.provider_progress_callback:
            self.provider_progress_callback(provider)

        initialized_provider = None
        try:
            try:
                initialized_provider = self[provider]
                # Rechecked for a provider this pool already holds, which
                # adoption does not: it may have gone on backoff since.
                excluded = not self._admits(provider)
            except ProviderExcludedError:
                excluded = True
            if excluded:
                logger.info('Provider %r is currently excluded (disabled, '
                            'throttled or discarded); not searching it', provider)
                discard()
                return finish(None, "skipped", "provider_excluded")
            results = self._call_current(
                provider, initialized_provider, lambda current: current.list_subtitles(video, to_request), invoked
            )
            seen = []
            out = []
            for s in results:
                # Validate that we got a proper subtitle object, not a string or other invalid type
                if not hasattr(s, 'id') or not hasattr(s, 'language'):
                    logger.warning('Provider %r returned invalid subtitle object (type: %s): %r',
                                   provider, type(s).__name__, s)
                    continue

                # Scoring and language bookkeeping dereference subtitle.language
                # (.alpha3/.basename); a degraded value such as a plain string would
                # abort the whole search, so drop just the broken subtitle here.
                if not isinstance(s.language, BabelfishLanguage):
                    logger.warning('Provider %r returned subtitle with invalid language (type: %s): %r',
                                   provider, type(s.language).__name__, s)
                    continue

                try:
                    self.lang_equals.update_subtitle(s)

                    if not self.blacklist.is_valid(provider, s):
                        continue

                    if not self.ban_list.is_valid(s):
                        continue

                    # Providers can expose multiple language variants of one archive
                    # under the same persistent subtitle ID. Language equality includes
                    # the country, script, forced and hearing-impaired flags.
                    key = (s.id, s.language)
                    if key in seen:
                        continue

                    s.radarrId = video.radarrId if hasattr(video, 'radarrId') else None
                    s.sonarrSeriesId = video.sonarrSeriesId if hasattr(video, 'sonarrSeriesId') else None
                    s.sonarrEpisodeId = video.sonarrEpisodeId if hasattr(video, 'sonarrEpisodeId') else None
                    s.arr_instance_id = getattr(video, 'arr_instance_id', None)
                    # Sports carries its event context on the video; the
                    # callback needs it at download time, when only the
                    # subtitle is in scope.
                    s.sports_context = getattr(video, 'sports_context', None)
                    # A media source item travels beside it, never through it.
                    s.source_context = getattr(video, 'source_context', None)

                    s.plex_media_fps = float(video.fps) if video.fps else None
                    out.append(s)
                    seen.append(key)
                except AttributeError as e:
                    logger.warning('Provider %r returned subtitle with missing attributes: %s', provider, e)
                    continue

            return finish(out, "success" if out else "empty")

        except ProviderItemExcludedError as error:
            logger.info('Provider %r was excluded for this item: %s', provider, error.reason)
            return finish([], "skipped", "provider_excluded")

        except ProviderExcludedError:
            # Refused by the worker once the request got its turn: the provider
            # went on backoff or was discarded while it waited. Nothing reached
            # the provider, so nothing is throttled.
            logger.info('Provider %r was excluded (throttled or discarded) while its request '
                        'waited for its turn; not searching it', provider)
            discard()
            return finish(None, "skipped", "provider_excluded")

        except ProviderCallInterruptedError:
            return finish([], "skipped", "provider_excluded")

        except ProviderBusyError:
            # A healthy provider serving other searches: no backoff, no
            # discard, and an empty list so the listing loops move on.
            logger.info('Provider %r did not get a turn within its timeout; not searching it', provider)
            return finish([], "skipped", "provider_busy")

        except APIThrottled as e:
            ids = {
                'radarrId': video.radarrId if hasattr(video, 'radarrId') else None,
                'sonarrSeriesId': video.sonarrSeriesId if hasattr(video, 'sonarrSeriesId') else None,
                'sonarrEpisodeId': video.sonarrEpisodeId if hasattr(video, 'sonarrEpisodeId') else None,
                'arr_instance_id': getattr(video, 'arr_instance_id', None),
            }
            # No line of its own: the throttle callback writes the one line
            # where the backoff is decided, so a second one here would give the
            # same event two records.
            self._notify_throttle(provider, e, ids=ids, language=next(iter(languages), None),
                                  sports_context=getattr(video, 'sports_context', None), operation="search",
                                  announce=True, provider_owner=failure_owner(), **_source_kwargs(video))
            discard()
            if detailed:
                return provider_search_failure(provider, e)

        except Exception as e:
            ids = {
                'radarrId': video.radarrId if hasattr(video, 'radarrId') else None,
                'sonarrSeriesId': video.sonarrSeriesId if hasattr(video, 'sonarrSeriesId') else None,
                'sonarrEpisodeId': video.sonarrEpisodeId if hasattr(video, 'sonarrEpisodeId') else None,
                'arr_instance_id': getattr(video, 'arr_instance_id', None),
            }
            # An expected condition logs nothing here: the one line belongs to
            # the throttle callback, which knows the backoff it recorded.
            if provider_failure_words(e) is None:
                _log_unexpected_provider_error(provider, e)
            self._notify_throttle(provider, e, ids=ids, language=next(iter(languages), None),
                                  sports_context=getattr(video, 'sports_context', None), operation="search",
                                  announce=True, provider_owner=failure_owner(), **_source_kwargs(video))
            discard()
            if detailed:
                return provider_search_failure(provider, e)

        finally:
            # After the throttle callback and the discard, so the next request
            # queued on this provider sees them.
            _outcome_recorded(invoked[-1][0] if invoked else initialized_provider)

    def list_subtitles(self, video, languages, exclude_providers=()):
        """List subtitles.

        patch: handle LanguageReverseError

        :param video: video to list subtitles for.
        :type video: :class:`~subliminal.video.Video`
        :param languages: languages to search for.
        :type languages: set of :class:`~babelfish.language.Language`
        :return: found subtitles.
        :rtype: list of :class:`~subliminal.subtitle.Subtitle`

        """
        subtitles = []
        excluded = set(exclude_providers or ())

        for name in self.providers:
            if name in excluded:
                continue
            # check discarded providers
            if name in self.discarded_providers:
                logger.debug('Skipping discarded provider %r', name)
                continue

            # list subtitles
            try:
                provider_subtitles = self.list_subtitles_provider(name, video, languages, discard_on_failure=True)
            except LanguageReverseError:
                logger.exception("Unexpected language reverse error in %s, skipping", name)
                continue

            if provider_subtitles is not None:
                subtitles.extend(provider_subtitles)

        return subtitles

    @staticmethod
    def _episode_candidate_is_valid(subtitle, orig_matches, matches):
        """Whether an episode candidate identifies the episode it claims to.

        download_best_subtitles refuses one that does not, so the prioritized
        listing has to apply the same rule before it calls a language satisfied
        and stops asking the remaining providers. Otherwise the search ends on
        a candidate the download then throws away and nothing is downloaded.

        ``orig_matches`` is the set as the provider reported it; ``matches`` is
        what compute_score left behind, which is where the hash decision lives.
        """
        if not getattr(subtitle, 'hash_verifiable', False) and "hash" in matches:
            # The provider cannot vouch for its own hash, so there is nothing
            # to verify the episode against and the candidate is not held to it.
            return True
        return ({"season", "episode"}.issubset(orig_matches)
                and ("series" in orig_matches or "imdb_id" in orig_matches))

    def _list_provider_stoppable(self, name, video, languages, cancel):
        """List one provider, ending early when ``cancel`` raises ``ListingStopped``.

        ``cancel`` is called before the provider is asked and every ``LISTING_STOP_POLL_SECONDS`` while
        its request is in flight. The request runs on a thread of its own so that a stop does not have
        to wait for it: it is abandoned, finishes when the provider answers or times out, and its
        answer is dropped. That one request is all that outlives the stop.
        """
        def check():
            try:
                cancel()
            except ListingStopped:
                raise
            except Exception:
                # The check could not read its answer, which is not the answer "stop". A database that is
                # locked for a moment must not end a search; the next poll asks again.
                logger.debug('The stop check of the listing failed; the listing goes on', exc_info=True)

        check()
        outcome = {}
        done = threading.Event()

        def ask():
            try:
                outcome['value'] = SZProviderPool.list_subtitles_provider(self, name, video, languages,
                                                                          discard_on_failure=True)
            except BaseException as error:
                outcome['error'] = error
            finally:
                done.set()

        worker = threading.Thread(target=contextvars.copy_context().run, args=(ask,), name=f'listing-{name}',
                                  daemon=True)
        worker.start()
        while not done.wait(LISTING_STOP_POLL_SECONDS):
            check()
        if 'error' in outcome:
            raise outcome['error']
        return outcome['value']

    def list_subtitles_prioritized(self, video, languages, min_score=0, provider_order=None, compute_score=None,
                                   exhaustive=False, report_stop=False, cancel=None):
        """List subtitles with priority-based provider search.

        Search providers in priority order. Stop only when every requested
        language has at least one subtitle meeting min_score, or all providers
        have been exhausted.

        When ``exhaustive=True`` (manual search), the early-exit on satisfied
        languages is disabled so every provider is queried and the user sees
        the full set of candidates regardless of score.

        With ``report_stop=True`` the result is ``(subtitles, stopped_at)``:
        the name of the provider that satisfied every language, or None when
        the listing ran to the end. A caller resumes after that provider when
        what it listed could not be downloaded.

        ``cancel``, when given, is a callable that raises ``ListingStopped`` to stop the listing and
        returns to go on. It is consulted before every provider and while a provider's request is in
        flight, and the ``ListingStopped`` ends the listing, carrying the reason the check gave. Any other
        error from it is logged at debug and the listing goes on.
        """
        from .score import compute_score as default_compute_score
        compute_score = compute_score or default_compute_score

        all_subtitles = []
        providers_to_search = provider_order if provider_order else list(self.providers)
        required_languages = {_language_forced_key(lang) for lang in languages} if languages else set()
        satisfied_languages = set()

        for name in providers_to_search:
            if name in self.discarded_providers:
                logger.debug('Skipping discarded provider %r', name)
                continue

            # Search this provider
            if cancel is None:
                provider_subtitles = SZProviderPool.list_subtitles_provider(self, name, video, languages,
                                                                            discard_on_failure=True)
            else:
                provider_subtitles = self._list_provider_stoppable(name, video, languages, cancel)

            if not provider_subtitles:
                continue

            # Filter out invalid subtitle objects (strings, None, etc.)
            valid_subtitles = []
            for subtitle in provider_subtitles:
                # Check if this is actually a subtitle object with get_matches method
                if not hasattr(subtitle, 'get_matches'):
                    logger.warning('Provider %s returned invalid subtitle object (type: %s): %r',
                                   name, type(subtitle).__name__, subtitle)
                    continue
                if not exhaustive and self._should_block_machine_translated(subtitle):
                    logger.debug(
                        '%r: Dropping third-party machine-translated subtitle in automatic search',
                        subtitle,
                    )
                    continue
                valid_subtitles.append(subtitle)
            
            if not valid_subtitles:
                continue

            # Check which requested languages are satisfied by this provider's results
            for subtitle in valid_subtitles:
                mismatch_reason = episode_mismatch_reason(subtitle, video)
                if mismatch_reason:
                    logger.debug(
                        "%r: Skipping wrong-episode candidate before scoring (%s)",
                        subtitle,
                        mismatch_reason,
                    )
                    continue
                try:
                    matches = subtitle.get_matches(video)
                except AttributeError:
                    logger.error("%r: Match computation failed", subtitle, exc_info=True)
                    continue
                except GuessitException as e:
                    # guessit cannot parse this subtitle's release text; skip only this subtitle
                    logger.error("%r: Match computation failed, subtitle skipped: %s", subtitle,
                                 (str(e).splitlines() or [""])[0][:200])
                    continue
                orig_matches = matches.copy()
                score, _ = compute_score(matches, subtitle, video, False)
                if score < min_score:
                    continue
                if isinstance(video, Episode) and not self._episode_candidate_is_valid(
                        subtitle, orig_matches, matches):
                    logger.debug("%r: Score %d clears the minimum but the candidate does not "
                                 "identify the episode, so it does not satisfy the language",
                                 subtitle, score)
                    continue
                if languages and not _subtitle_matches_requested_languages(subtitle, languages):
                    logger.debug("%r: Skipping satisfaction, language or forced flag does not match requested",
                                 subtitle)
                    continue
                satisfied_languages.add(_language_forced_key(subtitle.language))

            all_subtitles.extend(valid_subtitles)

            if not exhaustive and required_languages and satisfied_languages >= required_languages:
                logger.info('All requested languages satisfied after provider %s, stopping search', name)
                return (all_subtitles, name) if report_stop else all_subtitles

        return (all_subtitles, None) if report_stop else all_subtitles

    def download_subtitle(self, subtitle):
        """Download `subtitle`'s :attr:`~subliminal.subtitle.Subtitle.content`.

        patch: add retry functionality

        :param subtitle: subtitle to download.
        :type subtitle: :class:`~subliminal.subtitle.Subtitle`
        :return: `True` if the subtitle has been successfully downloaded, `False` otherwise.
        :rtype: bool
        """
        # check discarded providers
        if subtitle.provider_name in self.discarded_providers:
            logger.warning('Provider %r is discarded', subtitle.provider_name)
            return False

        # Once, before the first attempt: a connection error records a backoff
        # on the attempt that failed, and rechecking before every retry would
        # end the retries at the first one.
        if not self._admits(subtitle.provider_name):
            logger.info('Provider %r is currently excluded (disabled, '
                        'throttled or discarded); not downloading from it',
                        subtitle.provider_name)
            subtitle.skip_reason = 'provider_excluded'
            return False

        # A candidate a plugin found is downloaded by that plugin. When the plugin was detached while Bazarr+ ran
        # and the id now names a built-in provider, the built-in cannot read the candidate: it is
        # refused quietly, not handed over to fail and be recorded against a provider that did nothing wrong.
        owner = _provider_owner(subtitle.provider_name)
        registered = owner[0] if owner is not None else provider_registry[subtitle.provider_name]
        plugin_candidate = getattr(subtitle, 'hub_proxy', False)
        if plugin_candidate and registered is not None and not getattr(
                registered, 'hub_proxy', False):
            # Plain fields only: a log line must never raise, and the repr of a subtitle reads attributes a
            # candidate may not have.
            logger.info('Provider %r no longer serves the plugin that found subtitle %r; not downloading it',
                        subtitle.provider_name, getattr(subtitle, 'id', None))
            subtitle.skip_reason = 'provider_excluded'
            return False

        def download_from(instance):
            # Both the initial lookup and the retry of a retired instance may
            # have reached the built-in after the registry check above.
            if plugin_candidate and not getattr(instance, 'hub_proxy', False):
                raise ProviderCallInterruptedError(subtitle.provider_name)
            return instance.download_subtitle(subtitle)

        logger.info('Downloading subtitle %r', subtitle)
        tries = 0

        ids = {
            'radarrId': subtitle.radarrId if hasattr(subtitle, 'radarrId') else None,
            'sonarrSeriesId': subtitle.sonarrSeriesId if hasattr(subtitle, 'sonarrSeriesId') else None,
            'sonarrEpisodeId': subtitle.sonarrEpisodeId if hasattr(subtitle, 'sonarrEpisodeId') else None,
            'arr_instance_id': getattr(subtitle, 'arr_instance_id', None),
        }

        # Whether any of this download's own throttle calls recorded a backoff,
        # and the last exception that recorded one. The exception is saved only
        # together with a successful recording: an attempt whose callback
        # recorded nothing has no deadline of its own to name, and its
        # exception would only mislabel the backoff an earlier attempt left.
        # Every call below passes announce=False, so the attempts write their
        # line below the default filter; when the download stops, the one
        # visible line is written once, naming the deadline the throttle table
        # now holds.
        recorded = False
        recorded_error = None
        recorded_owner = None

        def failure_owner():
            return invoked[-1][1] if invoked else owner

        # retry downloading on failure until settings' download retry limit hit
        result = False
        try:
            while True:
                tries += 1
                initialized_provider = None
                invoked = []
                succeeded = False
                try:
                    if self.pre_download_hook:
                        self.pre_download_hook(subtitle)

                    try:
                        initialized_provider = self[subtitle.provider_name]
                    except KeyError:
                        # ProviderExcludedError, or a provider that left the registry after the admission check
                        # above (a plugin detached while Bazarr+ runs): refused quietly either way.
                        logger.info('Provider %r is currently excluded (disabled, '
                                    'throttled or discarded); not downloading from it',
                                    subtitle.provider_name)
                        subtitle.skip_reason = 'provider_excluded'
                        break
                    self._call_current(
                        subtitle.provider_name, initialized_provider, download_from, invoked,
                    )
                    if self.post_download_hook:
                        self.post_download_hook(subtitle)

                    succeeded = True
                except ProviderItemExcludedError as error:
                    logger.info('Provider %r was excluded for this item: %s', subtitle.provider_name, error.reason)
                    subtitle.skip_reason = 'provider_excluded'
                    break

                except ProviderCallInterruptedError:
                    subtitle.skip_reason = 'provider_excluded'
                    break

                except ProviderExcludedError:
                    # Refused by the worker once the request got its turn.
                    logger.info('Provider %r was excluded (throttled or discarded) while its request '
                                'waited for its turn; not downloading from it', subtitle.provider_name)
                    subtitle.skip_reason = 'provider_excluded'
                    break

                except ProviderBusyError:
                    logger.info('Provider %r did not get a turn within its timeout; not downloading from it',
                                subtitle.provider_name)
                    subtitle.skip_reason = 'provider_busy'
                    break

                except SubtitleCandidateRejected as e:
                    logger.warning('Subtitle candidate rejected: %s', e)
                    # Callers that only see False can still tell "nothing usable in
                    # this candidate" apart from a provider error, and name either.
                    subtitle.rejected_reason = str(e)
                    break

                except (requests.ConnectionError,
                        requests.exceptions.ProxyError,
                        requests.exceptions.SSLError,
                        requests.Timeout,
                        socket.timeout) as e:
                    # Every attempt still records its backoff, exactly as
                    # before; only where the visible line is written differs.
                    subtitle.download_error = e
                    if self._notify_throttle(subtitle.provider_name, e, ids=ids, language=subtitle.language,
                                             sports_context=getattr(subtitle, 'sports_context', None),
                                             operation="download", announce=False, provider_owner=failure_owner(),
                                             **_source_kwargs(subtitle)):
                        recorded = True
                        recorded_error = e
                        recorded_owner = failure_owner()

                except (rarfile.BadRarFile, MustGetBlacklisted) as e:
                    if self._notify_throttle(subtitle.provider_name, e, ids=ids, language=subtitle.language,
                                             sports_context=getattr(subtitle, 'sports_context', None),
                                             operation="download", announce=False, provider_owner=failure_owner(),
                                             **_source_kwargs(subtitle)):
                        recorded = True
                        recorded_error = e
                        recorded_owner = failure_owner()
                    break

                except Exception as e:
                    # Expected conditions are the callback's to say; everything
                    # else is a defect worth a traceback, once.
                    if provider_failure_words(e) is None:
                        _log_unexpected_provider_error(subtitle.provider_name, e)
                    subtitle.download_error = e
                    if self._notify_throttle(subtitle.provider_name, e, ids=ids, language=subtitle.language,
                                             sports_context=getattr(subtitle, 'sports_context', None),
                                             operation="download", announce=False, provider_owner=failure_owner(),
                                             **_source_kwargs(subtitle)):
                        recorded = True
                        recorded_error = e
                        recorded_owner = failure_owner()
                    self._discard_provider(subtitle.provider_name, failure_owner())
                    break

                finally:
                    # After the throttle callback and the discard, so the next
                    # request queued on this provider sees them.
                    _outcome_recorded(invoked[-1][0] if invoked else initialized_provider)

                if succeeded:
                    # check subtitle validity
                    if not subtitle.is_valid():
                        logger.error('Invalid subtitle')
                        break

                    if not os.environ.get("SZ_KEEP_ENCODING", False):
                        subtitle.normalize()

                    result = True
                    break

                if not _matches_provider_owner(subtitle.provider_name, failure_owner()):
                    break

                if tries == DOWNLOAD_TRIES:
                    self._discard_provider(subtitle.provider_name, failure_owner())
                    # The one line already says the provider is out of rotation,
                    # and the discard itself is unchanged, so this stays below
                    # the default filter.
                    logger.debug('Maximum retries reached for provider %r, discarding it',
                                 subtitle.provider_name)
                    break

                # don't hammer the provider
                logger.debug('Errors while downloading subtitle, retrying provider %r in %s seconds',
                             subtitle.provider_name, DOWNLOAD_RETRY_SLEEP)
                time.sleep(DOWNLOAD_RETRY_SLEEP)
                if not _matches_provider_owner(subtitle.provider_name, failure_owner()):
                    break
        finally:
            # Whatever way the download ended, by success, discard or refusal:
            # a backoff any attempt of this download recorded is standing and
            # the reader gets exactly one line for it, written once, after the
            # retries, naming the exception whose call recorded it. A download
            # whose calls recorded nothing announces nothing, even when the
            # table holds an older entry some other search left for the
            # provider.
            if (recorded and recorded_error is not None
                    and _matches_provider_owner(subtitle.provider_name, recorded_owner)):
                self._announce_throttle(subtitle.provider_name, recorded_error, operation="download")
        return result

    @classmethod
    def _score_subtitles(cls, subtitles, video, languages, hearing_impaired, *, rejected_sink=None):
        """(subtitle, score, score_without_hash, matches, orig_matches) tuples, best first."""
        use_hearing_impaired = hearing_impaired in ("prefer", "force HI")
        unsorted_subtitles = []

        for s in subtitles:
            # get the matches
            if not _subtitle_matches_requested_languages(s, languages):
                logger.debug("%r: Skipping, language not searched for", s)
                continue

            mismatch_reason = episode_mismatch_reason(s, video)
            if mismatch_reason:
                logger.debug(
                    "%r: Skipping wrong-episode candidate before scoring (%s)",
                    s,
                    mismatch_reason,
                )
                if rejected_sink is not None:
                    rejected_sink.append((s, mismatch_reason))
                continue

            try:
                cached = s.matches if hasattr(s, 'matches') and isinstance(s.matches, set) \
                    and len(s.matches) else None
                # A candidate may declare that its match set is only complete once it
                # has seen the video. Provider Hub candidates arrive from the worker
                # with a lean set of identifier matches already populated, so reusing
                # it here scored every one of them identically and the first listed
                # won, handing a user searching for a 2160p WEB release a Blu-ray
                # subtitle for another release group. Declared on the candidate rather
                # than sniffed from its class name, which a rename or a subclass would
                # silently defeat. Recomputation is idempotent: the augmented set is
                # derived from a frozen base, so the priority-ordered listing path,
                # which already computed it, gets the same answer twice.
                if cached is None or getattr(s, 'matches_need_video', False):
                    matches = s.get_matches(video)
                else:
                    matches = cached

            except AttributeError:
                logger.error("%r: Match computation failed", s, exc_info=True)
                continue
            except GuessitException as e:
                # guessit cannot parse this subtitle's release text; skip only this subtitle
                logger.error("%r: Match computation failed, subtitle skipped: %s", s,
                             (str(e).splitlines() or [""])[0][:200])
                continue

            orig_matches = matches.copy()

            logger.debug('%r: Found matches %r', s, matches)
            score, score_without_hash = compute_score(matches, s, video, use_hearing_impaired)
            unsorted_subtitles.append(
                (s, score, score_without_hash, matches, orig_matches))

        return sorted(unsorted_subtitles, key=operator.itemgetter(1, 2), reverse=True)

    _FALLBACK_PROVIDER_NAMES = frozenset({"autotranslate", "whisperai"})

    def download_best_subtitles(self, subtitles, video, languages, min_score=0, hearing_impaired=False, only_one=False,
                                use_original_format=False, fallback_allowed=False, candidate_sink=None,
                                defer_fallback_providers=False, candidate_guard=None):
        """Download the best matching subtitles.

        patch:
            - hearing_impaired is now string
            - add .score to subtitle
            - move all languages check further to the top (still necessary?)
            - optional candidate_sink reporting every scored candidate
            - fallback providers (autotranslate, whisperai) are tried strictly
              after regular providers satisfy or exhaust min_score

        :param subtitles: the subtitles to use.
        :type subtitles: list of :class:`~subliminal.subtitle.Subtitle`
        :param video: video to download subtitles for.
        :type video: :class:`~subliminal.video.Video`
        :param languages: languages to download.
        :type languages: set of :class:`~babelfish.language.Language`
        :param int min_score: minimum score for a subtitle to be downloaded.
        :param bool hearing_impaired: hearing impaired preference.
        :param bool only_one: download only one subtitle, not one per language.
        :param bool use_original_format: preserve original subtitles format
        :param list candidate_sink: when given, receives one record per scored
            candidate: provider name, release description, score and whether it
            was downloaded. The loop below stops at the first candidate under
            ``min_score``, so the rejected candidates a caller may want to
            inspect are exactly the ones it never visits; they are collected
            from the scored list instead. Purely a report: no provider is
            contacted for it.
        :return: downloaded subtitles.
        :rtype: list of :class:`~subliminal.subtitle.Subtitle`

        """
        is_episode = isinstance(video, Episode)
        max_score = MAX_SCORES['episode' if is_episode else 'movie']

        rejected_wrong_episode = []
        filtered_subtitles = [
            s for s in subtitles if not self._should_block_machine_translated(s)
        ]
        scored_subtitles = self._score_subtitles(
            filtered_subtitles,
            video,
            languages,
            hearing_impaired,
            rejected_sink=rejected_wrong_episode,
        )

        # download best subtitles, falling back on the next on error
        downloaded_subtitles = []
        # Providers whose remaining candidates this round leaves alone, logged
        # once each. A provider is often discarded by its own first failure
        # here, or by a concurrent search on the same pool, and every later
        # candidate of it would otherwise be refused with a warning of its own.
        # A download that was busy or excluded discards nothing, so those are
        # kept for this round only: a busy worker costs the round one wait,
        # not one per candidate, and a concurrent search may still use it.
        skip_reasons = {}
        skipped_providers = set()
        rejected_by_guard = {}

        def _try_tier(tier_candidates):
            for subtitle, score, _score_without_hash, matches, orig_matches in tier_candidates:
                # check score
                if score < min_score:
                    min_score_in_percent = round(min_score * 100 / max_score, 2) if min_score > 0 else 0
                    logger.info('%r: Score %d is below min_score: %d out of %d (or %r%%)',
                                subtitle, score, min_score, max_score, min_score_in_percent)
                    break

                # stop when all languages are downloaded
                if {str(s.language) for s in downloaded_subtitles} == languages:
                    logger.debug('All languages downloaded')
                    break

                # check downloaded languages
                if subtitle.language in {str(s.language) for s in downloaded_subtitles}:
                    logger.debug('%r: Skipping subtitle: already downloaded', subtitle.language)
                    continue

                # bail out if hearing_impaired was wrong
                if subtitle.hearing_impaired_verifiable and "hearing_impaired" not in matches and \
                        hearing_impaired in ("force HI", "force non-HI"):
                    logger.debug('%r: Skipping subtitle with score %d because hearing-impaired set to %s', subtitle,
                                 score, hearing_impaired)
                    continue

                if _hub_candidate_fails_forced_hi(subtitle, hearing_impaired):
                    logger.debug('%r: Skipping hub subtitle with score %d because it is not flagged hearing-impaired '
                                 'and hearing-impaired set to %s', subtitle, score, hearing_impaired)
                    continue

                if is_episode and not self._episode_candidate_is_valid(subtitle, orig_matches, matches):
                    logger.debug("%r: Skipping subtitle with score %d, because it doesn't match our series/episode",
                                 subtitle, score)
                    continue

                skip_reason = skip_reasons.get(subtitle.provider_name)
                if skip_reason is None and subtitle.provider_name in self.discarded_providers:
                    skip_reason = 'discarded'
                if skip_reason is not None:
                    if subtitle.provider_name not in skipped_providers:
                        skipped_providers.add(subtitle.provider_name)
                        logger.info('Skipping the remaining candidates of provider %r in this round (%s)',
                                    subtitle.provider_name, skip_reason)
                    continue

                # make sure to preserve original subtitles format if requested
                subtitle.use_original_format = use_original_format

                if candidate_guard is not None:
                    pre_reason = candidate_guard(subtitle, downloaded=False)
                    if pre_reason:
                        logger.info(
                            "%r: Skipping subtitle candidate before download (%s)",
                            subtitle,
                            pre_reason,
                        )
                        rejected_by_guard[id(subtitle)] = pre_reason
                        continue

                # download
                logger.debug("%r: Trying to download subtitle with matches %s, score: %s; release(s): %s", subtitle,
                             matches, score, subtitle.release_info)
                if self.download_subtitle(subtitle):
                    if candidate_guard is not None:
                        post_reason = candidate_guard(subtitle, downloaded=True)
                        if post_reason:
                            logger.info(
                                "%r: Skipping downloaded subtitle candidate (%s)",
                                subtitle,
                                post_reason,
                            )
                            rejected_by_guard[id(subtitle)] = post_reason
                            continue
                    subtitle.score = score
                    downloaded_subtitles.append(subtitle)

                    # stop after one successful download, not one attempted candidate
                    if only_one:
                        logger.debug('Only one subtitle downloaded')
                        break
                elif getattr(subtitle, 'skip_reason', None):
                    skip_reasons[subtitle.provider_name] = subtitle.skip_reason

        if defer_fallback_providers:
            try:
                from provider_hub.traits import is_fallback_provider
                from app.get_providers import get_provider_priority
            except Exception:
                is_fallback_provider = lambda name: name in self._FALLBACK_PROVIDER_NAMES  # noqa: E731
                get_provider_priority = lambda name: (  # noqa: E731
                    1000 if name == 'autotranslate' else 2000 if name == 'whisperai' else 100
                )

            regular_scored = [
                entry for entry in scored_subtitles
                if entry[0].provider_name not in self._FALLBACK_PROVIDER_NAMES
                and not is_fallback_provider(entry[0].provider_name)
            ]
            _try_tier(regular_scored)
            fallback_names = sorted(
                {
                    entry[0].provider_name
                    for entry in scored_subtitles
                    if entry[0].provider_name in self._FALLBACK_PROVIDER_NAMES
                    or is_fallback_provider(entry[0].provider_name)
                },
                key=lambda name: (get_provider_priority(name), name),
            )
            for tier_name in fallback_names:
                if tier_name == 'whisperai' and fallback_allowed:
                    continue  # handled by download_fallback_subtitles below
                tier = [
                    entry for entry in scored_subtitles
                    if entry[0].provider_name == tier_name
                ]
                if (
                    tier
                    and not (only_one and downloaded_subtitles)
                    and {str(s.language) for s in downloaded_subtitles} != languages
                ):
                    _try_tier(tier)
        else:
            _try_tier(scored_subtitles)

        if not downloaded_subtitles and fallback_allowed:
            downloaded_subtitles = self.download_fallback_subtitles(
                subtitles, video, languages, hearing_impaired=hearing_impaired,
                use_original_format=use_original_format)

        if candidate_sink is not None:
            # Identity, not equality: Subtitle equality is provider-defined and
            # two distinct candidates can compare equal.
            downloaded_ids = {id(s) for s in downloaded_subtitles}
            for subtitle, score, _score_without_hash, matches, orig_matches in scored_subtitles:
                record = {
                    'provider_name': subtitle.provider_name,
                    'release_info': getattr(subtitle, 'release_info', None),
                    'score': score,
                    'downloaded': id(subtitle) in downloaded_ids,
                    # The loop above rejects an episode subtitle that does not
                    # match the series and episode however high it scores, so a
                    # consumer reasoning about "would this have been downloaded"
                    # needs the same matches the loop tested.
                    'matches': sorted(orig_matches or ()),
                    # And what the score was actually computed from, which is
                    # not the same set: compute_score discards every match but
                    # the hash when one is present. A consumer reasoning about
                    # what this subtitle would score under other circumstances
                    # cannot tell that from the pre-score matches.
                    'scored_matches': sorted(matches or ()),
                }
                if id(subtitle) in rejected_by_guard:
                    record['rejected_reason'] = rejected_by_guard[id(subtitle)]
                candidate_sink.append(record)
            for subtitle, _reason in rejected_wrong_episode:
                candidate_sink.append({
                    'provider_name': subtitle.provider_name,
                    'release_info': getattr(subtitle, 'release_info', None),
                    'score': 0,
                    'downloaded': False,
                    'matches': [],
                    'scored_matches': [],
                    'rejected_reason': 'wrong_episode',
                })

        return downloaded_subtitles

    def download_fallback_subtitles(self, subtitles, video, languages, hearing_impaired=False,
                                    use_original_format=False, candidate_sink=None):
        """Transcribe with Whisper when nothing else could be downloaded.

        The caller has already checked that nothing was downloaded and that the
        fallback is allowed. Whisper's own candidates are tried best first,
        whatever their score, and the first one that downloads is returned.

        With ``candidate_sink`` the record a listing round already wrote for
        the candidate is flagged downloaded, so a caller reading the sink sees
        the fallback's outcome; a candidate no round scored is appended with
        the same record shape.
        """
        if 'whisperai' not in self.providers:
            return []

        whisper_subtitles = [
            s
            for s in subtitles
            if s.provider_name == 'whisperai'
            and not self._should_block_machine_translated(s)
        ]
        for subtitle, score, _score_without_hash, matches, orig_matches in self._score_subtitles(
                whisper_subtitles, video, languages, hearing_impaired):
            if _hub_candidate_fails_forced_hi(subtitle, hearing_impaired):
                logger.debug('%r: Skipping hub fallback subtitle because it is not flagged hearing-impaired '
                             'and hearing-impaired set to %s', subtitle, hearing_impaired)
                continue
            logger.info('BAZARR Bulk Task: Falling back to Whisper for %r', video.name)
            subtitle.use_original_format = use_original_format
            if self.download_subtitle(subtitle):
                subtitle.score = score
                if candidate_sink is not None:
                    described = {
                        'provider_name': subtitle.provider_name,
                        'release_info': getattr(subtitle, 'release_info', None),
                        'score': score,
                        'matches': sorted(orig_matches or ()),
                        'scored_matches': sorted(matches or ()),
                    }
                    for record in candidate_sink:
                        if record.get('downloaded') is False and all(
                                record.get(key) == value for key, value in described.items()):
                            record['downloaded'] = True
                            break
                    else:
                        candidate_sink.append(dict(described, downloaded=True))
                return [subtitle]

        return []

    def list_supported_languages(self):
        """List supported languages.

        :return: languages supported by the providers.
        :rtype: list of dicts

        """
        languages = []

        for name in self.providers:
            # list supported languages for a single provider
            try:
                provider_languages = self[name].languages
            except AttributeError:
                logger.exception("%s provider doesn't have a languages attribute", name)
                continue

            if provider_languages is None:
                logger.info("Skipping provider %s because it doesn't support any languages.", name)
                continue

            # add the languages for this provider
            languages.append({'provider': name, 'languages': self.lang_equals.check_set(set(provider_languages))})

        return languages

    def list_supported_video_types(self):
        """List supported video types.

        :return: video types supported by the providers.
        :rtype: tuple of video types

        """
        video_types = []

        for name in self.providers:
            # list supported video types for a single provider
            try:
                provider_video_type = self[name].video_types
            except AttributeError:
                logger.exception("%s provider doesn't have a video_types method", name)
                continue

            if provider_video_type is None:
                logger.info("Skipping provider %s because it doesn't support any video type.", name)
                continue

            # add the video types for this provider
            video_types.append({'provider': name, 'video_types': provider_video_type})

        return video_types

    def __repr__(self):
        return (
            f"{self.__class__.__name__} [{len(self.providers)} providers ({len(self.initialized_providers)} "
            f"initialized; {len(self.discarded_providers)} discarded)]"
        )


class SZAsyncProviderPool(SZProviderPool):
    """Subclass of :class:`ProviderPool` with asynchronous support for :meth:`~ProviderPool.list_subtitles`.

    :param int max_workers: maximum number of threads to use. If `None`, :attr:`max_workers` will be set
        to the number of :attr:`~ProviderPool.providers`.

    """

    def __init__(self, max_workers=None, *args, **kwargs):
        super(SZAsyncProviderPool, self).__init__(*args, **kwargs)

        #: Maximum number of threads to use
        self._max_workers_set = max_workers is not None
        self.max_workers = (max_workers or len(self.providers)) or 1
        logger.info("Using %d threads for %d providers (%s)", self.max_workers, len(self.providers), self.providers)

    def update(self, *args, **kwargs):
        updated = super().update(*args, **kwargs)

        if (len(self.providers) and not self._max_workers_set) and len(self.providers) != self.max_workers:
            logger.debug("This pool will use %d threads from now on", len(self.providers))
            self.max_workers = len(self.providers)

        return updated

    def list_subtitles_provider(self, provider, video, languages, detailed=False, discard_on_failure=False):
        provider_subtitles = None
        owner = _provider_owner(provider) if discard_on_failure else None
        try:
            if detailed:
                return super().list_subtitles_provider(provider, video, languages, detailed=True,
                                                       discard_on_failure=discard_on_failure)
            provider_subtitles = super().list_subtitles_provider(provider, video, languages,
                                                                 discard_on_failure=discard_on_failure)
        except LanguageReverseError:
            logger.exception("Unexpected language reverse error in %s, skipping", provider)
            if discard_on_failure:
                self._discard_provider(provider, owner)
            if detailed:
                return ProviderSearchResult(provider, status="error", reason="language_conversion")

        return provider, provider_subtitles

    def list_subtitles(self, video, languages, blacklist=None, ban_list=None, exclude_providers=()):
        if is_windows_special_path:
            return super(SZAsyncProviderPool, self).list_subtitles(
                video, languages, exclude_providers=exclude_providers
            )

        excluded = set(exclude_providers or ())
        providers = [p for p in self.providers if p not in excluded]
        if not providers:
            return []

        subtitles = []

        import contextvars

        parent_ctx = contextvars.copy_context()

        def _run_provider(ctx, provider):
            return ctx.run(
                self.list_subtitles_provider,
                provider,
                video,
                languages,
                discard_on_failure=True,
            )

        with ThreadPoolExecutor(self.max_workers) as executor:
            futures = [executor.submit(_run_provider, parent_ctx.copy(), p) for p in providers]
            for future in futures:
                _, provider_subtitles = future.result()
                if provider_subtitles is not None:
                    subtitles.extend(provider_subtitles)

        return subtitles

    def list_supported_languages(self):
        """List supported languages asynchronously.

        :return: languages supported by the providers.
        :rtype: list of dicts

        """
        languages = []

        def get_providers_languages(provider_name):
            provider_languages = None
            try:
                provider_languages = {'provider': provider_name, 'languages': self[provider_name].languages}
            except AttributeError:
                logger.exception("%s provider doesn't have a languages attribute", provider_name)

            return provider_languages

        with ThreadPoolExecutor(self.max_workers) as executor:
            for future in as_completed([executor.submit(get_providers_languages, x) for x in self.providers]):
                provider_languages = future.result()
                if provider_languages is None:
                    continue

                # add the languages for this provider
                languages.append(provider_languages)

        return languages

    def list_supported_video_types(self):
        """List supported video types asynchronously.

        :return: video types supported by the providers.
        :rtype: tuple of video types

        """
        video_types = []

        def get_providers_video_types(provider_name):
            provider_video_types = None
            try:
                provider_video_types = {'provider': provider_name,
                                        'video_types': self[provider_name].video_types}
            except AttributeError:
                logger.exception("%s provider doesn't have a video_types attribute", provider_name)

            return provider_video_types

        with ThreadPoolExecutor(self.max_workers) as executor:
            for future in as_completed([executor.submit(get_providers_video_types, x) for x in self.providers]):
                provider_video_types = future.result()
                if provider_video_types is None:
                    continue

                # add the languages for this provider
                video_types.append(provider_video_types)

        return video_types


if is_windows_special_path:
    SZAsyncProviderPool = SZProviderPool


def scan_video(path, dont_use_actual_file=False, hints=None, providers=None, skip_hashing=False,
               hash_from=None, fallback_guess=None):
    """Scan a video from a `path`.

    patch:
        - allow passing of hints/options to guessit
        - allow dry-run with dont_use_actual_file
        - add crap removal (obfuscated/scrambled)
        - trust plex's movie name

    :param str path: existing path to the video.
    :return: the scanned video.
    :rtype: :class:`~subliminal.video.Video`

    """
    hints = hints or {}

    # check for non-existing path
    if not dont_use_actual_file and not os.path.exists(path):
        raise ValueError('Path does not exist')

    # check video extension
    if not path.lower().endswith(VIDEO_EXTENSIONS):
        raise ValueError('%r is not a valid video extension' % os.path.splitext(path)[1])

    dirpath, filename = os.path.split(path)
    logger.info('Determining basic video properties for %r in %r', filename, dirpath)

    hints["single_value"] = True
    #    if "title" in hints:
    #        hints["expected_title"] = [hints["title"]]

    guessed_result = guessit(path, options=hints)

    logger.debug('GuessIt found: %s', json.dumps(guessed_result, cls=GuessitEncoder, indent=4, ensure_ascii=False))
    try:
        video = Video.fromguess(path, guessed_result)
    except GuessingError:
        if fallback_guess is None:
            raise
        video = Video.fromguess(path, {**fallback_guess, **guessed_result})
    video.hints = hints  # ?

    if dont_use_actual_file and not hash_from:
        return video

    # if all providers are throttled, skip hashing
    if not providers:
        skip_hashing = True

    # size and hashes
    if not skip_hashing:
        hash_path = hash_from or path
        video.size = os.path.getsize(hash_path)
        if video.size > 10485760:
            logger.debug('Size is %d', video.size)
            osub_hash = None

            if "bsplayer" in providers:
                video.hashes['bsplayer'] = osub_hash = hash_opensubtitles(hash_path)

            if "opensubtitlescom" in providers:
                video.hashes['opensubtitlescom'] = osub_hash = osub_hash or hash_opensubtitles(hash_path)

            if "shooter" in providers:
                video.hashes['shooter'] = hash_shooter(hash_path)

            if "thesubdb" in providers:
                video.hashes['thesubdb'] = hash_thesubdb(hash_path)

            if "napiprojekt" in providers:
                try:
                    video.hashes['napiprojekt'] = hash_napiprojekt(hash_path)
                except MemoryError:
                    logger.warning(u"Couldn't compute napiprojekt hash for %s", hash_path)

            if "napisy24" in providers:
                # Napisy24 uses the same hash as opensubtitles
                video.hashes['napisy24'] = osub_hash or hash_opensubtitles(hash_path)

            logger.debug('Computed hashes %r', video.hashes)
        else:
            logger.warning('Size is lower than 10MB: hashes not computed')

    return video


def external_subtitle_base(stem):
    """Strip a recognized language tag from a subtitle filename stem."""
    base, separator, suffix = stem.rpartition('.')
    if separator and (suffix.lower() in REGIONAL_LANGUAGE_ALIASES or is_m49_language_tag(suffix)):
        return base
    return ENDSWITH_LANGUAGECODE_RE.sub(
        lambda match: "" if match.group(1).lower() in FULL_LANGUAGE_LIST else match.group(0), stem)


def is_vobsub_pair(filename, regular_names):
    """A .sub with a companion .idx is a bitmap subtitle."""
    stem, extension = os.path.splitext(filename.lower())
    return extension == ".sub" and stem + ".idx" in regular_names


def search_external_subtitles_in_directory(path, languages=None, only_one=False, match_strictness="strict"):
    dirpath, filename = os.path.split(path)
    dirpath = dirpath or '.'
    fn_no_ext, fileext = os.path.splitext(filename)
    fn_no_ext_lower = fn_no_ext.lower() # unicodedata.normalize('NFC', fn_no_ext.lower())
    subtitles = {}

    entries = [entry for entry in scandir(dirpath) if entry.is_file(follow_symlinks=False)]
    # A VobSub pair: the .sub is image data its .idx indexes, not a text
    # subtitle, so it is never listed or language-guessed.
    names = {entry.name.lower() for entry in entries}

    for entry in entries:
        p = entry.name # unicodedata.normalize('NFC', entry.name)

        # keep only valid subtitle filenames
        if not p.lower().endswith(SUBTITLE_EXTENSIONS):
            continue

        # not p.lower().startswith(fileroot.lower()) or not

        p_root, p_ext = os.path.splitext(p)
        if not INCLUDE_EXOTIC_SUBS and p_ext not in (".srt", ".ass", ".ssa", ".vtt"):
            continue

        if is_vobsub_pair(p, names):
            continue

        if p_root.lower() == fn_no_ext_lower:
            # skip check for language code if the subtitle file name is the same as the video name
            subtitles[p] = None
            continue

        # extract potential forced/normal/default/hi tag
        # fixme: duplicate from subtitlehelpers
        split_tag = p_root.rsplit('.', 1)
        adv_tag = None
        if len(split_tag) > 1:
            adv_tag = split_tag[1].lower()
            if adv_tag in EXTERNAL_SUBTITLE_MODIFIERS:
                p_root = split_tag[0]

        forced = False
        if adv_tag:
            forced = "forced" in adv_tag

        hi = False
        if adv_tag:
            hi_tag = ["hi", "cc", "sdh"]
            hi = any(i for i in hi_tag if i in adv_tag)

        # add simplified/traditional chinese detection
        simplified_chinese = ["chs", "sc", "zhs", "hans", "zh-hans", "gb", "简", "简中", "简体", "简体中文", "中英双语",
                              "中日双语", "中法双语", "简体&英文"]
        traditional_chinese = ["cht", "tc", "zht", "hant", "zh-hant", "big5", "繁", "繁中", "繁体", "繁體", "繁体中文",
                               "繁體中文", "正體中文", "中英雙語", "中日雙語", "中法雙語", "繁体&英文"]
        p_root = p_root.replace('zh-TW', 'zht')

        # remove possible language code for matching
        p_root_bare = external_subtitle_base(p_root)

        p_root_lower = p_root_bare.lower()
        # comparing to both unicode normalization forms to prevent broking stuff and improve indexing on some platforms.
        filename_matches = fn_no_ext_lower in [p_root_lower, unicodedata.normalize('NFC', p_root_lower)]
        filename_contains = p_root_lower in fn_no_ext_lower

        if not filename_matches:
            if match_strictness == "strict" or (match_strictness == "loose" and not filename_contains):
                continue

        language = None

        # extract the potential language code
        try:
            language_code = p_root.rsplit(".", 1)[1].replace('_', '-')
            try:
                language = Language.fromietf(language_code)
                language.forced = forced
                language.hi = hi
            except (ValueError, LanguageReverseError):
                # add simplified/traditional chinese detection
                if any(ext in str(language_code) for ext in simplified_chinese):
                    language = Language.fromietf('zh')
                    language.forced = forced
                    language.hi = hi
                elif any(ext in str(language_code) for ext in traditional_chinese):
                    language = Language.fromietf('zh')
                    language.forced = forced
                    language.hi = hi
                else:
                    logger.error('Cannot parse language code %r', language_code)
                    language_code = None
        except IndexError:
            language_code = None

        if not language and not language_code and only_one:
            language = Language.rebuild(next(iter(languages)), forced=forced, hi=hi)

        subtitles[p] = language

    logger.debug('Found subtitles %r', subtitles)

    return subtitles


def search_external_subtitles(path, languages=None, only_one=False, match_strictness="strict"):
    """
    wrap original search_external_subtitles function to search multiple paths for one given video
    # todo: cleanup and merge with _search_external_subtitles
    """
    video_path, video_filename = os.path.split(path)
    subtitles = {}
    for folder_or_subfolder in [video_path] + CUSTOM_PATHS:
        # folder_or_subfolder may be a relative path or an absolute one
        try:
            abspath = six.text_type(os.path.abspath(
                os.path.join(*[video_path if not os.path.isabs(folder_or_subfolder) else "", folder_or_subfolder,
                               video_filename])))
        except Exception as e:
            logger.error("skipping path %s because of %s", repr(folder_or_subfolder), e)
            continue
        logger.debug("external subs: scanning path %s", abspath)

        if os.path.isdir(os.path.dirname(abspath)):
            subtitles.update(search_external_subtitles_in_directory(
                abspath, languages=languages, only_one=only_one, match_strictness=match_strictness))
    logger.debug("external subs: found %s", subtitles)
    return subtitles


def list_all_subtitles(videos, languages, **kwargs):
    """List all available subtitles.

    patch: remove video check, it has been done before

    The `videos` must pass the `languages` check of :func:`check_video`.

    All other parameters are passed onwards to the :class:`ProviderPool` constructor.

    :param videos: videos to list subtitles for.
    :type videos: set of :class:`~subliminal.video.Video`
    :param languages: languages to search for.
    :type languages: set of :class:`~babelfish.language.Language`
    :return: found subtitles per video.
    :rtype: dict of :class:`~subliminal.video.Video` to list of :class:`~subliminal.subtitle.Subtitle`

    """
    listed_subtitles = defaultdict(list)

    # return immediatly if no video passed the checks
    if not videos:
        return listed_subtitles

    # list subtitles
    with SZProviderPool(**kwargs) as pool:
        for video in videos:
            logger.info('Listing subtitles for %r', video)
            subtitles = pool.list_subtitles(video, languages - video.subtitle_languages)
            listed_subtitles[video].extend(subtitles)
            logger.info('Found %d subtitle(s)', len(subtitles))

    return listed_subtitles


def list_supported_languages(pool_class, **kwargs):
    with pool_class(**kwargs) as pool:
        return pool.list_supported_languages()


def list_supported_video_types(pool_class, **kwargs):
    with pool_class(**kwargs) as pool:
        return pool.list_supported_video_types()


def download_subtitles(subtitles, pool_class=ProviderPool, **kwargs):
    r"""Download :attr:`~subliminal.subtitle.Subtitle.content` of `subtitles`.

    :param subtitles: subtitles to download.
    :type subtitles: list of :class:`~subliminal.subtitle.Subtitle`
    :param pool_class: class to use as provider pool.
    :type pool_class: :class:`ProviderPool`, :class:`AsyncProviderPool` or similar
    :param \*\*kwargs: additional parameters for the provided `pool_class` constructor.

    """
    with pool_class(**kwargs) as pool:
        for subtitle in subtitles:
            logger.info('Downloading subtitle %r with score %s', subtitle, subtitle.score)
            pool.download_subtitle(subtitle)


def download_best_subtitles(videos, languages, min_score=0, hearing_impaired=False, only_one=False,
                            pool_class=ProviderPool, throttle_time=0, **kwargs):
    r"""List and download the best matching subtitles.

    The `videos` must pass the `languages` and `undefined` (`only_one`) checks of :func:`check_video`.

    :param videos: videos to download subtitles for.
    :type videos: set of :class:`~subliminal.video.Video`
    :param languages: languages to download.
    :type languages: set of :class:`~babelfish.language.Language`
    :param int min_score: minimum score for a subtitle to be downloaded.
    :param bool hearing_impaired: hearing impaired preference.
    :param bool only_one: download only one subtitle, not one per language.
    :param pool_class: class to use as provider pool.
    :type pool_class: :class:`ProviderPool`, :class:`AsyncProviderPool` or similar
    :param \*\*kwargs: additional parameters for the provided `pool_class` constructor.
    :return: downloaded subtitles per video.
    :rtype: dict of :class:`~subliminal.video.Video` to list of :class:`~subliminal.subtitle.Subtitle`

    """
    downloaded_subtitles = defaultdict(list)

    # check videos
    checked_videos = []
    for video in videos:
        if not check_video(video, languages=languages, undefined=only_one):
            logger.info('Skipping video %r', video)
            continue
        checked_videos.append(video)

    # return immediately if no video passed the checks
    if not checked_videos:
        return downloaded_subtitles

    got_multiple = len(checked_videos) > 1

    # download best subtitles
    with pool_class(**kwargs) as pool:
        for video in checked_videos:
            logger.info('Downloading best subtitles for %r', video)
            subtitles = pool.download_best_subtitles(pool.list_subtitles(video, languages - video.subtitle_languages),
                                                     video, languages, min_score=min_score,
                                                     hearing_impaired=hearing_impaired, only_one=only_one,
                                                     compute_score=compute_score)
            logger.info('Downloaded %d subtitle(s)', len(subtitles))
            downloaded_subtitles[video].extend(subtitles)

            if got_multiple and throttle_time:
                logger.debug("Waiting %ss before continuing ...", throttle_time)
                time.sleep(throttle_time)

    return downloaded_subtitles


def get_subtitle_path(video_path, language=None, extension='.srt', forced_tag=False, hi_tag=False, tags=None,
                      m49_language_tag=False):
    """Get the subtitle path using the `video_path` and `language`.

    :param str video_path: path to the video.
    :param language: language of the subtitle to put in the path.
    :type language: :class:`~babelfish.language.Language`
    :param str extension: extension of the subtitle.
    :param bool forced_tag: is the subtitles forced/foreign?
    :param bool hi_tag: is the subtitles hearing-impaired?
    :param list tags: list of custom tags
    :param bool m49_language_tag: write UN M.49 region tags (e.g. ``es-419``) when one is mapped for the country.
    :return: path of the subtitle.
    :rtype: str

    """
    subtitle_root = os.path.splitext(video_path)[0]

    if language:
        subtitle_root += '.' + (m49_basename(language) if m49_language_tag else str(language.basename))

        tags = tags or []
        hi_extension = os.environ.get("SZ_HI_EXTENSION", "hi")

        if forced_tag:
            tags.append("forced")

        elif hi_tag:
            tags.append(hi_extension)

        if tags:
            subtitle_root += ".%s" % "-".join(tags)

    return subtitle_root + extension


# pysubs2 names a format, the filesystem names a file, and the two vocabularies
# do not match: pysubs2 calls SAMI "sami" and MPL2 "mpl2" while the files are
# .smi and .mpl. Saving under the parser's name produces an extension nothing in
# Bazarr indexes, so the subtitle it just downloaded still reads as missing.
SUBTITLE_FORMAT_EXTENSIONS = {
    "sami": "smi",
    "mpl2": "mpl",
    "microdvd": "sub",
    "tmp": "txt",
}


def save_subtitles(file_path, subtitles, single=False, directory=None, chmod=None, formats=("srt",),
                   tags=None, path_decoder=None, debug_mods=False, write_subtitle=None, *,
                   write_selected_subtitle=None, m49_language_tag=False):
    """Save subtitles on filesystem.

    Subtitles are saved in the order of the list. If a subtitle with a language has already been saved, other subtitles
    with the same language are silently ignored.

    The extension used is `.lang.srt` by default or `.srt` is `single` is `True`, with `lang` being the IETF code for
    the :attr:`~subliminal.subtitle.Subtitle.language` of the subtitle.

    :param file_path: video file path
    :param formats: list of "srt" and "vtt"
    :param subtitles: subtitles to save.
    :type subtitles: list of :class:`~subliminal.subtitle.Subtitle`
    :param bool single: save a single subtitle, default is to save one subtitle per language.
    :param str directory: path to directory where to save the subtitles, default is next to the video.
    :param write_subtitle: optional callback receiving each exact destination and encoded content.
        Returning False declines that file.
    :param write_selected_subtitle: alternative writer that also receives the selected subtitle as a keyword.
    :return: the saved subtitles
    :rtype: list of :class:`~subliminal.subtitle.Subtitle`

    patch: unicode path problems
    """

    logger.debug("Subtitle formats requested: %r", formats)

    saved_subtitles = []
    for subtitle in subtitles:
        # check content
        if subtitle.content is None or subtitle.text is None:
            logger.error('Skipping subtitle %r: no content', subtitle)
            continue

        # check language
        if subtitle.language in set(s.language.basename for s in saved_subtitles):
            logger.debug('Skipping subtitle %r: language already saved', subtitle)
            continue

        # create subtitle path
        # Explicit, verifiable non-HI metadata takes precedence over punctuation.
        # Missing metadata must still use the heuristic; a default False on the
        # legacy hearing_impaired flag is not an explicit provider declaration.
        reports_verified_non_hi = (
            getattr(subtitle, 'hearing_impaired_verifiable', False) is True
            and getattr(subtitle, '_reported_hearing_impaired', None) is False
        )
        # Forced subtitles are never tagged HI: their bracketed cues and lyrics are not HI markers, and
        # a .hi tag would make the upgrade job treat them as normal subtitles.
        if (not reports_verified_non_hi and subtitle.text and subtitle.format == 'srt' and (hasattr(subtitle.language, 'hi') and
                                                            not subtitle.language.hi) and
                not getattr(subtitle.language, 'forced', False) and
                parse_for_hi_regex(subtitle_text=subtitle.text, alpha3_language=subtitle.language.alpha3 if
                                   (hasattr(subtitle, 'language') and hasattr(subtitle.language, 'alpha3')) else None)):
            subtitle.language.hi = True

        # When the remove_HI mod is applied the saved file no longer carries HI cues, so clear
        # the HI flags as well, not just the filename tag. Downstream history/DB recording reads
        # these attributes; leaving them set records a stripped subtitle as hearing-impaired.
        if subtitle.mods and any(m == 'remove_HI' or m.startswith('remove_HI(') for m in subtitle.mods):
            if hasattr(subtitle, 'hearing_impaired'):
                subtitle.hearing_impaired = False
            if hasattr(subtitle, 'language') and hasattr(subtitle.language, 'hi'):
                subtitle.language.hi = False

        subtitle_path = get_subtitle_path(file_path, None if single else subtitle.language,
                                          forced_tag=subtitle.language.forced, hi_tag=subtitle.language.hi, tags=tags,
                                          m49_language_tag=m49_language_tag)
        if directory is not None:
            subtitle_path = os.path.join(directory, os.path.split(subtitle_path)[1])

        if path_decoder:
            subtitle_path = path_decoder(subtitle_path)

        # force unicode
        subtitle_path = UnicodeDammit(subtitle_path).unicode_markup

        subtitle.storage_path = subtitle_path

        writer = (partial(write_selected_subtitle, selected_subtitle=subtitle)
                  if write_selected_subtitle is not None else write_subtitle)
        written_path = None
        declined = False
        for format in formats:
            extension = SUBTITLE_FORMAT_EXTENSIONS.get(format, format)
            if extension != "srt":
                subtitle_path = os.path.splitext(subtitle_path)[0] + (u".%s" % extension)

            logger.debug(u"Saving %r to %r", subtitle, subtitle_path)
            content = subtitle.get_modified_content(format=format, debug=debug_mods)
            if content:
                if writer is not None:
                    # A writer can reject a destination after the provider has returned.
                    if writer(subtitle_path, content) is False:
                        declined = True
                        continue
                else:
                    if os.path.exists(subtitle_path):
                        os.remove(subtitle_path)
                    with open(subtitle_path, 'wb') as f:
                        f.write(content)
                written_path = subtitle.storage_path = subtitle_path
            else:
                logger.error(u"Something went wrong when getting modified subtitle for %s", subtitle)

        if declined and written_path is None:
            subtitle.storage_path = None
            continue

        # change chmod if requested
        if chmod and written_path is not None:
            try:
                from subtitles.tools.subsync_engines import apply_mode_best_effort
            except ImportError:
                os.chmod(written_path, chmod)
            else:
                apply_mode_best_effort(written_path, chmod)

        saved_subtitles.append(subtitle)

        # check single
        if single:
            break

    return saved_subtitles


def refine(video, episode_refiners=None, movie_refiners=None, **kwargs):
    r"""Refine a video using :ref:`refiners`.

    patch: add traceback logging

    .. note::

        Exceptions raised in refiners are silently passed and logged.

    :param video: the video to refine.
    :type video: :class:`~subliminal.video.Video`
    :param tuple episode_refiners: refiners to use for episodes.
    :param tuple movie_refiners: refiners to use for movies.
    :param \*\*kwargs: additional parameters for the :func:`~subliminal.refiners.refine` functions.

    """
    refiners = ()
    if isinstance(video, Episode):
        refiners = episode_refiners or ('metadata', 'tvdb', 'omdb')
    elif isinstance(video, Movie):
        refiners = movie_refiners or ('metadata', 'omdb')
    for refiner in refiners:
        logger.info('Refining video with %s', refiner)
        try:
            refiner_manager[refiner].plugin(video, **kwargs)
        except Exception:
            logger.error('Failed to refine video: %s', traceback.format_exc())
