# coding=utf-8

import glob
import logging
import os
from dataclasses import dataclass


@dataclass(frozen=True)
class SourcePaths:
    primary: str
    secondaries: list


# Priority order when multiple variants of the same language are on disk.
# Lower number wins. Plain SRT is preferred over HI, HI over forced.
_PLAIN = 0
_HI = 1
_FORCED = 2

_SYNC_ENGINES = ("ffsubsync", "autosubsync", "alass", "lapse")


def resolve_source_paths(video_path, languages):
    """Find single-language SRT files on disk matching the requested codes.

    Accepts plain, HI, and forced variants. When one language has several
    variants on disk, prefers plain, then HI, then forced; when it has several
    filename spellings at the same priority, the lowest path wins. Sync-engine
    outputs (.ffsubsync, .autosubsync, .alass, .lapse) and combined outputs are never
    picked.

    Custom-language filename tags (e.g. .zh-TW.srt to zt, .pt-BR.srt to pb) are
    resolved through CustomLanguage as a fallback, after the plain 2-letter
    form fails, and only from the isolated tag segment.

    Returns SourcePaths if every requested language has a matching file,
    None if any is missing.

    languages: ordered list of code2 strings. First is primary.
    """
    if not languages or len(languages) < 2:
        return None

    base = os.path.splitext(os.path.basename(video_path))[0]
    if not base:
        return None

    from .naming import external_subtitles_search_dirs

    search_dirs = external_subtitles_search_dirs(video_path)

    candidates = []
    for d in search_dirs:
        if d and os.path.isdir(d):
            # Sorted so a plain-priority tie between two spellings of the
            # same language (.zh-TW and .zht both mean zt) resolves the same
            # way on every run, instead of following directory order.
            candidates.extend(
                sorted(
                    glob.glob(
                        os.path.join(glob.escape(d), f"{glob.escape(base)}.*.srt")
                    )
                )
            )

    # Map of code -> (priority, path). Lower priority wins.
    by_code = {}
    for path in candidates:
        match = _extract_code_and_priority(base, path)
        if match is None:
            continue
        code, priority = match
        existing = by_code.get(code)
        if existing is None or priority < existing[0]:
            by_code[code] = (priority, path)

    paths = []
    for code in languages:
        if code not in by_code:
            logging.debug("BAZARR combine: missing source %s for %s", code, video_path)
            return None
        paths.append(by_code[code][1])

    return SourcePaths(primary=paths[0], secondaries=paths[1:])


def _extract_code_and_priority(base, path):
    """Return (code, priority) for a usable single-language SRT.

    Recognizes <base>.<tag>.srt (priority _PLAIN),
    <base>.<tag>.hi.srt and <base>.<tag>.sdh.srt and <base>.<tag>.cc.srt
    (priority _HI), and <base>.<tag>.forced.srt (priority _FORCED).

    <tag> is a plain 2-letter lowercase code, or, when that does not apply, a
    CustomLanguage filename tag such as .zh-TW or .pt-BR mapped to its code2
    (zt, pb). The custom lookup is a fallback, never a pre-empt: 2-letter codes
    are ISO 639-1 and must not be re-read as a custom tag (.sc is Sardinian,
    not Simplified Chinese). It also sees the isolated tag only, so neither the
    video's own name nor a neighbouring segment can supply a tag.

    Returns None for combined outputs, sync-engine outputs, and anything that
    does not match a recognized single-language pattern.
    """
    filename = os.path.basename(path)
    if not filename.startswith(base + "."):
        return None
    rest = filename[len(base) + 1 :]
    parts = rest.rsplit(".", 1)
    if len(parts) != 2 or parts[1] != "srt":
        return None
    middle = parts[0]

    # Combined outputs use ".combined-" (e.g. en.combined-hu). Do not treat
    # every hyphen as combined: custom langs legitimately use tags like zh-TW.
    # The modifier whitelist below rejects these names too; this keeps the
    # "never re-combine a combined file" rule explicit and independent of it.
    if "combined-" in middle.lower():
        return None

    segments = middle.split(".")

    # Sync-engine outputs are never combine sources, including custom-lang tags
    # such as zh-TW.ffsubsync.srt.
    if segments[-1].lower() in _SYNC_ENGINES:
        return None

    # Exactly <tag> or <tag>.<modifier>, where the tag is normally one segment
    # but is two for the handful of aliases CustomLanguage spells with a dot in
    # them, .es.ar being the one that exists today. Anything longer is another
    # artifact (or another edition's file, since the glob only prefix-tests the
    # base name).
    tag, rest = _split_tag(segments)
    if tag is None or len(rest) > 1:
        return None

    if not rest:
        modifier, priority = None, _PLAIN
    else:
        modifier = rest[0].lower()
        if modifier in ("hi", "sdh", "cc"):
            priority = _HI
        elif modifier == "forced":
            priority = _FORCED
        else:
            return None

    # The modifier goes down with the tag: some custom-language aliases exist
    # only in the forced or HI lists, so the bare tag alone resolves to nothing.
    code = _language_code_from_tag(tag, modifier)
    if code is None:
        return None

    return code, priority


def _split_tag(segments):
    """(tag, remaining segments), or (None, ...) when there is no usable tag.

    A tag is one segment, and it has to stay that way: accepting any two
    segments would read Movie.en.pt.srt as Portuguese, since ".en.pt" ends in
    ".pt". The exception is an alias CustomLanguage itself spells with a dot,
    which is matched exactly rather than by suffix.
    """
    if len(segments) >= 2:
        candidate = ".".join(segments[:2]).lower()
        if candidate in _dotted_custom_aliases():
            return candidate, segments[2:]

    if not segments:
        return None, []

    return segments[0], segments[1:]


_dotted_aliases = None


def _dotted_custom_aliases():
    """The custom-language aliases that are spelled with a dot inside them.

    Read off CustomLanguage rather than hardcoded, so an alias added there does
    not silently stop resolving here.
    """
    global _dotted_aliases
    if _dotted_aliases is not None:
        return _dotted_aliases

    aliases = set()
    try:
        from languages.custom_lang import CustomLanguage

        for subclass in CustomLanguage.__subclasses__():
            for extension in getattr(subclass, "_extensions", ()) or ():
                stripped = extension.lstrip(".").lower()
                if "." in stripped:
                    aliases.add(stripped)
    except Exception:
        logging.debug(
            "BAZARR combine: could not read the custom-language aliases", exc_info=True
        )

    _dotted_aliases = aliases
    return _dotted_aliases


def _language_code_from_tag(tag, modifier=None):
    """Map one isolated filename tag to a language code2, or None.

    CustomLanguage is asked first, because it is what the regular subtitle
    indexer asks: it is what lets .zh-TW / .pt-BR / .es-MX resolve to the
    zt / pb / ea codes profiles request, and equally what decides the tags that
    are ambiguous. ".sc" is both Sardinian's ISO 639-1 code and Simplified
    Chinese's alias, and the indexer reads it as Chinese, so the subtitle
    already in Bazarr's table for that file is Chinese. Reading it as Sardinian
    here would report a source missing that the rest of the application can
    see, and offer a Chinese subtitle to a Sardinian combine.

    An ISO 639-1 code is next, and the bare tag last: Bazarr registers
    synthetic 2-letter codes of its own, "me" for Montenegrin, which has no ISO
    code at all, and a profile really can ask for it.

    A tag is one filename segment, so CustomLanguage's single dotted spelling,
    .es.ar, is deliberately not honoured: accepting a two-segment tag would
    also read Movie.en.pt.srt as Portuguese, since ".en.pt" ends in ".pt".
    """
    code = _custom_language_code(tag, modifier)
    if code is not None:
        return code

    if len(tag) == 2 and tag.isalpha() and tag.islower():
        return tag

    return None


_custom_language_cls = None
_custom_language_unavailable = False


def _custom_language_code(tag, modifier=None):
    """Map a CustomLanguage filename tag (zh-TW, pt-BR, cht, ...) to its code2.

    The tag is matched in isolation, as ".<tag>.srt", because
    CustomLanguage.get_alpha_type substring-matches the name it is given: fed a
    whole filename it reads "Elephant.hi.srt" as Traditional Chinese HI, since
    "hant.hi" is inside "elephant.hi". Modifiers are handled by the caller, so
    only the bare code is used here.
    """
    global _custom_language_cls, _custom_language_unavailable
    if _custom_language_cls is None:
        if _custom_language_unavailable:
            return None
        try:
            from languages.custom_lang import CustomLanguage
        except Exception:
            # Remember the failure: Python does not cache failed imports, and
            # this runs once per candidate file.
            _custom_language_unavailable = True
            logging.debug(
                "BAZARR combine: CustomLanguage unavailable, custom-language "
                "filename tags will not resolve",
                exc_info=True,
            )
            return None
        _custom_language_cls = CustomLanguage

    # subtitle_path is deliberately None: it only feeds CustomLanguage's fuzzy
    # whole-path checks, and the video path must not influence the tag.
    custom_code = _custom_language_cls.found_external(f".{tag}.srt", None)
    if not custom_code and modifier:
        # Aliases such as 繁體中文 are listed only under forced or HI, so the
        # bare tag finds nothing. The modifier was validated by the caller, so
        # this is still a tag matched in isolation, not a whole filename.
        custom_code = _custom_language_cls.found_external(
            f".{tag}.{modifier}.srt", None
        )
    if not custom_code:
        return None
    code = custom_code.split(":", 1)[0]
    if len(code) != 2 or not code.isalpha() or not code.islower():
        return None
    return code
