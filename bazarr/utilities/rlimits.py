# coding=utf-8

DEFAULT_OPEN_FILE_LIMIT = 65536
_FALLBACK_OPEN_FILE_LIMITS = (16384, 10240, 4096)


def raise_open_file_limit(
    target: int = DEFAULT_OPEN_FILE_LIMIT,
) -> tuple[int, int] | None:
    """Raise the process soft RLIMIT_NOFILE toward target without exceeding hard.

    Linux containers frequently inherit a 1024 soft limit with a much higher
    hard ceiling. Under multi-provider fanout, SQLite WAL handles, Waitress
    threads, and sandboxed worker pipes can exhaust 1024 file descriptors with
    EMFILE. Raising the soft limit at startup requires no extra privileges and
    never loosens worker sandboxes, which enforce their own tighter nofile cap
    in provider_hub.sandbox.launcher.

    When hard is RLIM_INFINITY (such as macOS where kern.maxfilesperproc caps
    setrlimit below RLIM_INFINITY), step down through smaller ceilings if the
    initial target is rejected.
    """
    try:
        import resource
    except ImportError:
        return None
    limit_key = getattr(resource, "RLIMIT_NOFILE", None)
    if limit_key is None or target <= 0:
        return None
    try:
        soft, hard = resource.getrlimit(limit_key)
    except (OSError, ValueError):
        return None
    rlim_inf = getattr(resource, "RLIM_INFINITY", -1)
    desired = target if hard == rlim_inf else min(target, hard)
    if soft == rlim_inf or soft >= desired:
        return (soft, hard)
    candidates = [desired]
    for fallback in _FALLBACK_OPEN_FILE_LIMITS:
        capped = fallback if hard == rlim_inf else min(fallback, hard)
        if soft < capped < desired and capped not in candidates:
            candidates.append(capped)
    for candidate in candidates:
        try:
            resource.setrlimit(limit_key, (candidate, hard))
            return resource.getrlimit(limit_key)
        except (OSError, ValueError):
            continue
    return None
