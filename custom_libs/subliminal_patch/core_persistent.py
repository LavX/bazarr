# coding=utf-8
from __future__ import absolute_import

from collections import defaultdict
import contextvars
from concurrent.futures import (
    ThreadPoolExecutor,
    as_completed,
    Future,
    TimeoutError as FTimeout,
)
import logging
import threading
import time
from typing import Dict, Optional, Tuple

from guessit.api import GuessitException
from subliminal.core import check_video

logger = logging.getLogger(__name__)

# list_all_subtitles, list_supported_languages, list_supported_video_types, download_subtitles, download_best_subtitles
def list_all_subtitles(videos, languages, pool_instance, min_score=0, cancel=None, on_outcome=None):
    listed_subtitles = defaultdict(list)

    # return immediatly if no video passed the checks
    if not videos:
        return listed_subtitles

    for video in videos:
        logger.info("Listing subtitles for %r", video)
        # Only a caller that can be stopped passes a check, so a pool that has no use for one is not asked.
        stoppable = {'cancel': cancel} if cancel is not None else {}
        if on_outcome is None:
            subtitles = pool_instance.list_subtitles_prioritized(
                video, languages - video.subtitle_languages, min_score=min_score,
                exhaustive=True, **stoppable,
            )
        else:
            subtitles = _list_with_outcomes(pool_instance, video, languages - video.subtitle_languages,
                                            cancel, on_outcome)
        listed_subtitles[video].extend(subtitles)
        logger.info("Found %d subtitle(s)", len(subtitles))

    return listed_subtitles


def _list_with_outcomes(pool, video, languages, cancel, on_outcome):
    from .core import ProviderSearchResult
    from .score import compute_score

    subtitles = []
    for name in list(pool.providers):
        if name in pool.discarded_providers:
            on_outcome(ProviderSearchResult(name, status="skipped", reason="provider_excluded"))
            continue
        result = _list_provider_with_outcome(pool, name, video, languages, cancel)
        on_outcome(result)
        valid = [subtitle for subtitle in result.subtitles if hasattr(subtitle, 'get_matches')]
        # Match methods can cache their set on the subtitle. Preserve the
        # exhaustive listing's preliminary scoring before the manual rows
        # read those matches, even though its early-exit score is unused.
        for subtitle in valid:
            try:
                matches = subtitle.get_matches(video)
            except AttributeError:
                logger.exception("%r: Match computation failed", subtitle)
                continue
            except GuessitException as e:
                # guessit cannot parse this subtitle's release text; skip only this subtitle
                logger.error("%r: Match computation failed, subtitle skipped: %s", subtitle,
                             (str(e).splitlines() or [""])[0][:200])
                continue
            compute_score(matches, subtitle, video, False)
        subtitles.extend(valid)
    return subtitles


def _list_provider_with_outcome(pool, name, video, languages, cancel):
    from .core import LISTING_STOP_POLL_SECONDS, ListingStopped, SZProviderPool

    def ask():
        return SZProviderPool.list_subtitles_provider(pool, name, video, languages,
                                                     detailed=True, discard_on_failure=True)

    if cancel is None:
        return ask()

    def check():
        try:
            cancel()
        except ListingStopped:
            raise
        except Exception:
            logger.debug('The stop check of the listing failed; the listing goes on', exc_info=True)

    check()
    outcome = {}
    done = threading.Event()

    def run():
        try:
            outcome['value'] = ask()
        except BaseException as error:
            outcome['error'] = error
        finally:
            done.set()

    threading.Thread(target=contextvars.copy_context().run, args=(run,), name=f'listing-{name}',
                     daemon=True).start()
    while not done.wait(LISTING_STOP_POLL_SECONDS):
        check()
    if 'error' in outcome:
        raise outcome['error']
    return outcome['value']


def list_supported_languages(pool_instance):
    return pool_instance.list_supported_languages()


def list_supported_video_types(pool_instance):
    return pool_instance.list_supported_video_types()


def download_subtitles(subtitles, pool_instance):
    for subtitle in subtitles:
        logger.info("Downloading subtitle %r with score %s", subtitle, subtitle.score)
        pool_instance.download_subtitle(subtitle)


def download_best_subtitles(
    videos,
    languages,
    pool_instance,
    min_score=0,
    hearing_impaired=False,
    only_one=False,
    use_original_format=False,
    use_provider_priority=True,
    fallback_allowed=False,
    candidate_sink=None,
    candidate_guard=None,
    **kwargs
):
    """``candidate_sink``, when given, is a list that receives one record per
    scored candidate (see ``SZProviderPool.download_best_subtitles``). It is
    filled from the results the search already produced, so passing it costs no
    additional provider request. With more than one video the records of every
    video land in the same list."""
    downloaded_subtitles = defaultdict(list)

    # check videos
    checked_videos = []
    for video in videos:
        if not check_video(video, languages=languages, undefined=only_one):
            logger.info("Skipping video %r", video)
            continue
        checked_videos.append(video)

    # return immediately if no video passed the checks
    if not checked_videos:
        return downloaded_subtitles

    # download best subtitles
    for video in checked_videos:
        logger.info("Downloading best subtitles for %r", video)
        if use_provider_priority:
            subtitles = _download_prioritized(
                video, languages, pool_instance, min_score=min_score, hearing_impaired=hearing_impaired,
                only_one=only_one, use_original_format=use_original_format,
                fallback_allowed=fallback_allowed, candidate_sink=candidate_sink,
                candidate_guard=candidate_guard,
            )
        else:
            to_list = languages - video.subtitle_languages
            # Keep WhisperAI out of the initial score-mode fan-out so expensive
            # audio/language detection never runs unless regular providers and
            # Auto Translate come up empty with fallback_allowed=True.
            listed = pool_instance.list_subtitles(
                video, to_list, exclude_providers=("whisperai",)
            )
            guard_kwargs = {"candidate_guard": candidate_guard} if candidate_guard is not None else {}
            subtitles = pool_instance.download_best_subtitles(
                listed,
                video,
                languages,
                min_score=min_score,
                hearing_impaired=hearing_impaired,
                only_one=only_one,
                use_original_format=use_original_format,
                fallback_allowed=False,
                candidate_sink=candidate_sink,
                defer_fallback_providers=True,
                **guard_kwargs,
            )
            if (
                not subtitles
                and fallback_allowed
                and "whisperai" in pool_instance.providers
                and "whisperai" not in pool_instance.discarded_providers
            ):
                listed_whisper, _ = pool_instance.list_subtitles_prioritized(
                    video,
                    to_list,
                    min_score=min_score,
                    provider_order=["whisperai"],
                    exhaustive=False,
                    report_stop=True,
                )
                subtitles = pool_instance.download_fallback_subtitles(
                    listed_whisper,
                    video,
                    languages,
                    hearing_impaired=hearing_impaired,
                    use_original_format=use_original_format,
                    candidate_sink=candidate_sink,
                )
        logger.info("Downloaded %d subtitle(s)", len(subtitles))
        downloaded_subtitles[video].extend(subtitles)

    return downloaded_subtitles


def _download_prioritized(video, languages, pool_instance, min_score, hearing_impaired, only_one,
                          use_original_format, fallback_allowed, candidate_sink, candidate_guard=None):
    """The priority waterfall: list until every language is satisfied, then
    download, and when a language is still missing afterwards carry on from
    the provider after the one the listing stopped at.

    The listing decides on scores, so the provider that satisfied it may still
    fail to deliver: a quota, a broken file, a discard by a concurrent search.
    Each round lists providers the earlier rounds did not reach, so every
    provider is asked at most once and every candidate a round downloads from
    is new. The order is taken once, so a concurrent pool.update() cannot make
    the search revisit or skip a provider.
    """
    order = list(pool_instance.providers)
    to_list = languages - video.subtitle_languages
    to_download = set(languages)
    remaining = order
    downloaded = []
    listed_by_rounds = []
    queried = set()

    while True:
        # exhaustive=False is the default, but spelling it out here keeps
        # the auto/scheduled download intent obvious and prevents a silent
        # behavior change if the default ever flips. The exhaustive path
        # is reserved for manual searches (see list_all_subtitles).
        listed, stopped_at = pool_instance.list_subtitles_prioritized(
            video, to_list, min_score=min_score, provider_order=remaining, exhaustive=False,
            report_stop=True,
        )
        listed_by_rounds.extend(listed)
        # The listing walked the order from its start until the provider that
        # satisfied it, or to its end: those are the providers this round
        # asked, the ones that came up empty included.
        queried.update(remaining if stopped_at is None
                       else remaining[:remaining.index(stopped_at) + 1])
        # Whisper is the costliest source and runs only once the whole
        # waterfall has come up empty, never between two rounds.
        guard_kwargs = {"candidate_guard": candidate_guard} if candidate_guard is not None else {}
        downloaded.extend(pool_instance.download_best_subtitles(
            listed,
            video,
            to_download,
            min_score=min_score,
            hearing_impaired=hearing_impaired,
            only_one=only_one,
            use_original_format=use_original_format,
            fallback_allowed=False,
            candidate_sink=candidate_sink,
            **guard_kwargs,
        ))
        if only_one and downloaded:
            break

        # Per language: a language that downloaded is not searched again. The
        # whole language is compared, not just its alpha3 code, or a profile
        # asking for two languages that share one code (plain English and
        # English (GB)) would stop searching the second one as soon as the
        # first one downloaded.
        delivered = {subtitle.language for subtitle in downloaded}
        to_list = {language for language in to_list if language not in delivered}
        to_download = {language for language in to_download if language not in delivered}
        if not to_list or stopped_at is None:
            break

        # Never pass an empty order: list_subtitles_prioritized reads it as
        # "no order given" and would start the waterfall over. Whisper stays
        # out of the later rounds, the way the comment above promises: it is
        # the costliest source and runs only once the whole waterfall has come
        # up empty, never between two rounds.
        remaining = [name for name in order[order.index(stopped_at) + 1:]
                     if name not in pool_instance.discarded_providers and name != 'whisperai']
        if not remaining:
            break
        logger.info("Nothing downloaded for %s from provider %s, which satisfied the search; "
                    "continuing with %s", ", ".join(sorted(str(language) for language in to_list)),
                    stopped_at, ", ".join(remaining))

    if not downloaded and fallback_allowed:
        # Whisper was kept out of the later rounds, so a whisper ordered after
        # the provider that satisfied the listing was never asked: its
        # candidates reach the fallback only through the rounds' listings, so
        # it is listed here, once, for the fallback. A whisper a round already
        # asked, even when it came up empty, is not consulted again, and a
        # discarded whisper is not consulted again either.
        if ('whisperai' in order
                and 'whisperai' not in pool_instance.discarded_providers
                and 'whisperai' not in queried):
            listed_whisper, _ = pool_instance.list_subtitles_prioritized(
                video, to_list, min_score=min_score, provider_order=['whisperai'],
                exhaustive=False, report_stop=True)
            listed_by_rounds.extend(listed_whisper)
        downloaded = pool_instance.download_fallback_subtitles(
            listed_by_rounds, video, languages, hearing_impaired=hearing_impaired,
            use_original_format=use_original_format, candidate_sink=candidate_sink,
        )

    return downloaded


# ---- Shared bounded executor for compat fanout ----
#
# A single process-wide ThreadPoolExecutor is shared across every
# compat fanout. The previous design created (and abandoned) a fresh
# executor per request, which under repeated timed-out searches would
# accumulate background threads without any global cap. Sharing one
# bounded pool gives us:
#   - hard ceiling on total live provider threads
#   - back-pressure when many fanouts time out at once: new submissions
#     queue inside the pool instead of spawning more OS threads
#   - observable abandoned-future count
# Workers whose providers blocked on network I/O still finish
# out-of-band because Python cannot cancel a blocking requests.get().
# What changed is that they now finish inside this bounded pool.

_DEFAULT_MAX_WORKERS = 32
_DEFAULT_MAX_CONCURRENT_FANOUTS = 4

_pool_lock = threading.Lock()
_executor: Optional[ThreadPoolExecutor] = None
_fanout_sem: Optional[threading.Semaphore] = None
_pool_max_workers = _DEFAULT_MAX_WORKERS
_pool_max_fanouts = _DEFAULT_MAX_CONCURRENT_FANOUTS

_abandoned_lock = threading.Lock()
_abandoned: Dict[Future, Tuple[str, float]] = {}
_abandoned_total = 0  # all-time counter, for diagnostics


def _read_settings() -> Tuple[int, int]:
    """Pool-sizing knobs from settings, with defensive fallbacks."""
    try:
        from app.config import settings
        max_workers = max(4, int(getattr(
            settings.compat_endpoint, "fanout_max_workers",
            _DEFAULT_MAX_WORKERS,
        )))
        max_fanouts = max(1, int(getattr(
            settings.compat_endpoint, "max_concurrent_fanouts",
            _DEFAULT_MAX_CONCURRENT_FANOUTS,
        )))
    except Exception:
        return _DEFAULT_MAX_WORKERS, _DEFAULT_MAX_CONCURRENT_FANOUTS
    return max_workers, max_fanouts


def _get_pool() -> Tuple[ThreadPoolExecutor, threading.Semaphore]:
    """Lazy-init the shared executor and concurrency semaphore."""
    global _executor, _fanout_sem, _pool_max_workers, _pool_max_fanouts
    with _pool_lock:
        if _executor is None:
            _pool_max_workers, _pool_max_fanouts = _read_settings()
            _executor = ThreadPoolExecutor(
                max_workers=_pool_max_workers,
                thread_name_prefix="compat-fanout",
            )
            _fanout_sem = threading.Semaphore(_pool_max_fanouts)
            logger.info(
                "compat fanout pool initialised: max_workers=%d "
                "max_concurrent_fanouts=%d",
                _pool_max_workers, _pool_max_fanouts,
            )
        return _executor, _fanout_sem


def _reap_abandoned() -> None:
    """Drop completed abandoned futures from the registry. The pool
    keeps internal refs to running futures; this just prevents the
    diagnostics dict from growing unboundedly."""
    with _abandoned_lock:
        done = [f for f in _abandoned if f.done()]
        for f in done:
            _abandoned.pop(f, None)


def fanout_stats() -> dict:
    """Snapshot for tests and diagnostics."""
    _reap_abandoned()
    with _abandoned_lock:
        pending = len(_abandoned)
    with _pool_lock:
        max_workers = _pool_max_workers
        max_fanouts = _pool_max_fanouts
        live = _executor is not None
    return {
        "live": live,
        "max_workers": max_workers,
        "max_concurrent_fanouts": max_fanouts,
        "abandoned_pending": pending,
        "abandoned_total": _abandoned_total,
    }


def reset_pool() -> None:
    """Tear down the shared executor and clear the abandoned registry.
    Intended for tests and for code paths that change the pool's sizing
    knobs (config save). New fanouts after reset will lazily re-init.

    A concurrent fanout that already captured a reference to the old
    executor before reset can still submit work to it briefly; the
    submission path uses _safe_submit() which retries against a fresh
    pool if it hits the executor-after-shutdown RuntimeError."""
    global _executor, _fanout_sem, _abandoned_total
    with _pool_lock:
        ex = _executor
        _executor = None
        _fanout_sem = None
    if ex is not None:
        ex.shutdown(wait=False, cancel_futures=True)
    with _abandoned_lock:
        _abandoned.clear()
        _abandoned_total = 0


def _safe_submit(executor: ThreadPoolExecutor, fn, *args, **kwargs):
    """Submit fn to the captured executor; if it was shutdown by a
    concurrent reset_pool() (config change), grab a fresh executor and
    retry once. Returning the Future as if nothing happened keeps the
    fanout's as_completed() loop oblivious to the swap; futures from
    two pools mix fine since as_completed accepts an arbitrary set."""
    try:
        return executor.submit(fn, *args, **kwargs)
    except RuntimeError:
        # Most likely "cannot schedule new futures after shutdown".
        # Reload and retry exactly once.
        fresh, _ = _get_pool()
        return fresh.submit(fn, *args, **kwargs)


def _health_outcome(status: str, success_outcome: str) -> Optional[str]:
    """Translate a detailed search result into a health-tracker outcome.

    A detailed call reports a failure by RETURNING a ProviderSearchResult, not
    by raising, so reading "the future did not raise, therefore the provider is
    healthy" marks every provider failure as a success. Wiring on_result up
    without this would have fed the tracker nothing but "ok" and left the
    escalating discard exactly as dead as it was with no callback at all.

    "skipped" returns None: the provider does not serve this target, which is
    a fact about the search, not about the provider's health.
    """
    if status in ("success", "empty"):
        return success_outcome
    if status == "skipped":
        return None
    if status == "timeout":
        return "timeout"
    return "exception"


def _log_wall_outcome(provider: str, status: str, latency_s: float) -> None:
    """Record a wall-clock outcome on the same logger provider_search_failure
    writes to.

    Everything that reaches the caller as a provider outcome used to be logged
    from exactly one place, provider_search_failure, which the wall path never
    goes through. So the only outcomes an operator could see in the log were
    the ones a provider raised, while the abandonment path, the one that
    produced most of the unhappy rows on screen, left no trace at all. A report
    of "the UI shows three timeouts the backend never recorded" is then
    unanswerable from the log.
    """
    logging.getLogger("provider_search").info(
        "Provider search outcome: provider=%s status=%s elapsed_ms=%d",
        provider, status, int(latency_s * 1000),
    )


def list_all_subtitles_parallel(videos, languages, pool_instance,
                                 per_provider_timeout: int = 5,
                                 wall_timeout: int = 8,
                                 exclude_providers=None,
                                 on_result=None,
                                 on_outcome=None):
    """Parallel fanout with a hard wall-clock timeout, sharing one
    bounded executor process-wide.

    Used exclusively by the compat endpoint. DO NOT replace
    list_subtitles_prioritized for existing code paths.

    Contract:
      - Submits every non-excluded provider to the shared compat-fanout
        ThreadPoolExecutor (bounded; see module docstring).
      - Iterates `as_completed(futures, timeout=wall_timeout)` so the
        wall is enforced by cpython itself, not by a per-iteration check.
      - On wall expiry, any future that finished before the wall but was
        not yet yielded is harvested (no results dropped); futures still
        running are reported as "abandoned" via on_outcome and registered
        in the module-level abandoned set so they remain observable.
      - A future still queued when the wall fires is cancelled and
        reported as "not_started". It never reached a worker, so it made
        no request and is not evidence about the provider at all. That
        is a different fact from "abandoned" (the provider was working
        and we stopped waiting) and from "timeout" (the provider itself
        blew a deadline), and the three are kept apart because the
        caller turns them into user-visible text and into backoff.
      - Concurrency cap: a process-wide semaphore allows at most
        max_concurrent_fanouts simultaneous fanouts. If the cap is hit
        for longer than wall_timeout, the request degrades to "no
        results" rather than spawning more background work.

    Invariant (load-bearing): `out[video].extend(...)` is called ONLY
    from the calling thread, never from a worker thread or done-callback.
    The dogpile.cache.region write path reads `out` after this function
    returns; if a worker mutated it concurrently, the cached dict would
    grow after the cache entry was frozen. Do not refactor to
    add_done_callback(...) writing to `out`.

    Args:
      per_provider_timeout: latency threshold above which a successful
        provider is labeled "slow" via on_result. Advisory only - does
        not cut providers off (the wall does that).
      wall_timeout: hard budget for the whole fanout, in seconds.
      exclude_providers: iterable of provider names to skip entirely.
      on_result: optional callable ``(name, outcome, latency_ms) -> None``
        reports health when there is an outcome for the current owner.
        Skipped searches and abandonment before a provider is called have no
        health outcome. Outcomes:
        ``"ok"`` (returned within per_provider_timeout),
        ``"slow"`` (returned, but over threshold),
        ``"exception"`` (raised),
        ``"abandoned"`` (wall fired while the provider was working),
        ``"not_started"`` (wall fired before a worker picked it up).
        ``"not_started"`` is deliberately not one of the health
        tracker's failure outcomes: the provider was never asked.
    """
    global _abandoned_total
    exclude = set(exclude_providers or ())
    out = defaultdict(list)
    if not videos:
        return out
    providers = [p for p in pool_instance.providers
                 if p not in getattr(pool_instance, "discarded_providers", set())
                 and p not in exclude]
    def emit_outcome(result, latency_ms=0):
        if on_outcome is not None:
            on_outcome(result, latency_ms)

    from .core import ProviderSearchResult, _provider_attempt_observer, provider_search_failure
    from .extensions import provider_registry

    if on_outcome is not None:
        for name in pool_instance.providers:
            if name not in providers:
                emit_outcome(ProviderSearchResult(name, status="skipped", reason="provider_excluded"))

    if not providers:
        return out

    executor, sem = _get_pool()
    _reap_abandoned()

    # The wall_timeout is the contract caller's hard budget for the
    # whole fanout. Track a deadline so the semaphore wait, future
    # submission, and as_completed iteration ALL fit inside it. Without
    # this, a saturated semaphore could double the effective wall.
    deadline = time.monotonic() + float(wall_timeout)

    if not sem.acquire(timeout=float(wall_timeout)):
        logger.warning(
            "compat fanout: dropped (concurrency cap reached, wall=%ds)",
            wall_timeout,
        )
        for name in providers:
            emit_outcome(ProviderSearchResult(name, status="saturated", reason="capacity"))
        return out

    try:
        for video in videos:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                # Sem wait consumed the entire budget. Skip the fanout
                # rather than start work the caller no longer has time
                # to wait for.
                logger.warning(
                    "compat fanout: dropped (no budget left after "
                    "concurrency wait, wall=%ds)",
                    wall_timeout,
                )
                for name in providers:
                    emit_outcome(ProviderSearchResult(name, status="saturated", reason="capacity"))
                return out

            futures: Dict[Future, str] = {}
            start_times: Dict[Future, float] = {}
            owners = {}
            attempted = {}
            # Health needs the detailed status too: a skipped search (including
            # an interrupted release) says nothing about the provider's health.
            options = {"detailed": True} if on_outcome is not None or on_result is not None else {}
            def search_provider(name, video, languages, attempts=attempted, **options):
                def observe(provider, owner):
                    if provider == name:
                        attempts[name] = owner

                token = _provider_attempt_observer.set(observe)
                try:
                    return pool_instance.list_subtitles_provider(name, video, languages, **options)
                finally:
                    _provider_attempt_observer.reset(token)

            search = search_provider if on_result is not None else pool_instance.list_subtitles_provider
            for p in providers:
                if on_result is not None:
                    owners[p] = provider_registry.owner(p)
                fut = _safe_submit(executor, search, p, video, languages, **options)
                futures[fut] = p
                start_times[fut] = time.monotonic()

            slow_threshold = float(per_provider_timeout)
            processed = set()

            def _emit(name, outcome, latency_s):
                if on_result is not None:
                    try:
                        # A detached call still has an outcome for its caller,
                        # but it cannot change the health of the new owner.
                        with provider_registry.lock:
                            owner = attempted.get(name)
                            if outcome == "abandoned" and name in attempted and owner is None:
                                # The search reached the pool but had yet to call a provider.
                                return
                            if provider_registry.owner(name) == (owner or owners[name]):
                                on_result(name, outcome, int(latency_s * 1000))
                    except Exception:
                        logger.debug("on_result callback raised", exc_info=True)

            def _ingest(fut, name, latency_s):
                # Process a done future: record outcome, extend `out` on success.
                try:
                    result = fut.result(timeout=0)
                except Exception as error:
                    _emit(name, "exception", latency_s)
                    emit_outcome(provider_search_failure(name, error), int(latency_s * 1000))
                    return
                health = "slow" if latency_s > slow_threshold else "ok"
                if isinstance(result, ProviderSearchResult):
                    emit_outcome(result, int(latency_s * 1000))
                    subs = result.subtitles
                    health = _health_outcome(result.status, health)
                elif isinstance(result, tuple) and len(result) == 2:
                    _, subs = result
                else:
                    subs = result
                if health is not None:
                    _emit(name, health, latency_s)
                if subs:
                    out[video].extend(subs)

            try:
                for fut in as_completed(futures, timeout=remaining):
                    processed.add(fut)
                    _ingest(fut, futures[fut],
                             time.monotonic() - start_times[fut])
            except FTimeout:
                pass
            finally:
                # Three groups left:
                #   1. futures that finished but weren't yielded before
                #      the wall - harvest their results.
                #   2. futures still queued (never picked up by a worker
                #      because the shared pool was saturated) - cancel
                #      them so no provider work runs after the caller
                #      has returned. cancel() returns True only when the
                #      future hadn't started yet.
                #   3. futures already running - cannot be cancelled.
                #      Report abandoned and register them so they're
                #      observable. They keep running in the shared pool;
                #      max_workers caps the total background work
                #      regardless of how many fanouts have been
                #      abandoned.
                now = time.monotonic()
                still_running = []
                for fut, name in futures.items():
                    if fut in processed:
                        continue
                    latency_s = now - start_times[fut]
                    if fut.done() and not fut.cancelled():
                        _ingest(fut, name, latency_s)
                    elif fut.cancel():
                        # Was queued, not running. No work happened, no
                        # work will happen, and the provider was never
                        # contacted. Reporting that as a timeout blames
                        # a provider for our own scheduling, so it gets
                        # its own outcome and does not count against the
                        # provider's health.
                        _emit(name, "not_started", latency_s)
                        _log_wall_outcome(name, "not_started", latency_s)
                        emit_outcome(ProviderSearchResult(name, status="not_started",
                                                          reason="fanout_capacity"),
                                     int(latency_s * 1000))
                    else:
                        _emit(name, "abandoned", latency_s)
                        _log_wall_outcome(name, "abandoned", latency_s)
                        emit_outcome(ProviderSearchResult(name, status="abandoned",
                                                          reason="wall_timeout"),
                                     int(latency_s * 1000))
                        still_running.append((fut, name))
                if still_running:
                    with _abandoned_lock:
                        for fut, name in still_running:
                            _abandoned[fut] = (name, now)
                        _abandoned_total += len(still_running)
    finally:
        sem.release()
    return out
