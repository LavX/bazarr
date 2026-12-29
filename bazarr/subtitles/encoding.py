"""Decode subtitle documents for reading or translation."""

from __future__ import annotations

import codecs
from typing import Any


_UNKNOWN_LANGUAGE_TOKENS = frozenset(
    {"", "und", "unknown", "none", "null", "zxx", "mul", "mis"}
)


def _normalize_encoding_name(encoding: str | None) -> str:
    if not encoding:
        return ""
    try:
        return codecs.lookup(encoding).name
    except LookupError:
        return encoding.strip().lower().replace("_", "-")


def _resolve_language_hint(language: Any) -> tuple[str | None, str | None, str | None]:
    """Resolve a language code or object into ``(alpha3, script, country)``."""
    if language is None:
        return None, None, None

    alpha3 = getattr(language, "alpha3", None)
    if isinstance(alpha3, str) and alpha3.strip():
        code = alpha3.strip().lower()
        if code in _UNKNOWN_LANGUAGE_TOKENS:
            return None, None, None
        script = getattr(language, "script", None)
        country = getattr(language, "country", None)
        return (
            code,
            str(script) if script else None,
            str(country).upper() if country else None,
        )

    if not isinstance(language, str):
        return None, None, None

    raw = language.strip()
    if not raw:
        return None, None, None

    # Strip Bazarr modifiers like ":hi", ":forced", ":combined-en".
    base = raw.split(":", 1)[0].strip()
    lower = base.lower().replace("_", "-")
    if lower in _UNKNOWN_LANGUAGE_TOKENS:
        return None, None, None

    # Check Bazarr custom languages first (e.g. pb, zt, ea, spl).
    try:
        from languages.custom_lang import CustomLanguage

        for attr in ("alpha2", "alpha3", "code"):
            custom = CustomLanguage.from_value(lower, attr)
            if custom is not None:
                subzero_lang = CustomLanguage.subzero_language(custom)
                return _resolve_language_hint(subzero_lang)
    except Exception:
        pass

    # Try babelfish / subzero Language parsing (handles IETF tags like zh-TW, pt-BR, sr-Latn).
    try:
        from subzero.language import Language

        if "-" in base:
            parsed = Language.fromietf(base)
            return _resolve_language_hint(parsed)
    except Exception:
        pass

    # Try Bazarr alpha2 -> alpha3 table and subzero Language.
    token = lower
    script_hint: str | None = None
    country_hint: str | None = None
    if "-" in base:
        parts = base.split("-")
        token = parts[0].lower()
        for part in parts[1:]:
            if len(part) == 4 and part.isalpha() and script_hint is None:
                script_hint = part.title()
            elif (
                (len(part) == 2 and part.isalpha())
                or (len(part) == 3 and part.isdigit())
            ) and country_hint is None:
                country_hint = part.upper()
            else:
                return None, None, None

    resolved_alpha3: str | None = None
    if len(token) == 2 and token.isalpha():
        try:
            from languages.get_languages import alpha3_from_alpha2

            mapped = alpha3_from_alpha2(token)
            if isinstance(mapped, str) and len(mapped) == 3:
                resolved_alpha3 = mapped.lower()
        except Exception:
            pass
        if resolved_alpha3 is None:
            try:
                from subzero.language import Language

                parsed = Language.fromalpha2(token)
                resolved_alpha3 = parsed.alpha3.lower()
            except Exception:
                pass
    elif len(token) == 3 and token.isalpha():
        try:
            from subzero.language import Language

            parsed = Language(token)
            resolved_alpha3 = parsed.alpha3.lower()
        except Exception:
            resolved_alpha3 = None

    if not resolved_alpha3 or resolved_alpha3 in _UNKNOWN_LANGUAGE_TOKENS:
        return None, None, None
    return resolved_alpha3, script_hint, country_hint


def _detect_bomless_utf16(raw: bytes) -> tuple[str, str] | None:
    """Detect UTF-16 LE/BE without a BOM using ASCII null-byte parity."""
    if len(raw) < 4 or len(raw) % 2 != 0:
        return None
    sample_len = min(len(raw), 4096)
    sample_len -= sample_len % 2
    sample = raw[:sample_len]
    if b"\x00" not in sample:
        return None

    even_nulls = sample[0::2].count(0)
    odd_nulls = sample[1::2].count(0)
    pairs = sample_len // 2
    threshold = max(2, pairs // 4)

    candidate: str | None = None
    if odd_nulls >= threshold and odd_nulls > even_nulls * 2:
        candidate = "utf-16-le"
    elif even_nulls >= threshold and even_nulls > odd_nulls * 2:
        candidate = "utf-16-be"
    if candidate is None:
        return None

    try:
        text = raw.decode(candidate)
    except UnicodeDecodeError:
        return None
    if "\x00" in text:
        return None
    return text.lstrip("\ufeff"), candidate


def _japanese_script_score(text: str) -> int:
    """Score decoded Japanese text to separate Shift-JIS/CP932 from EUC-JP."""
    score = 0
    for ch in text:
        code = ord(ch)
        if 0x3040 <= code <= 0x30FF or 0x4E00 <= code <= 0x9FFF:
            # Hiragana, Katakana, CJK Unified Ideographs
            score += 2
        elif 0x3000 <= code <= 0x303F or 0xFF01 <= code <= 0xFF5E:
            # CJK symbols/punctuation, full-width ASCII
            score += 1
        elif 0xFF61 <= code <= 0xFF9F or 0xE000 <= code <= 0xF8FF:
            # Half-width Katakana or Private Use Area (typical EUC-JP misread as CP932)
            score -= 2
        elif code < 0x20 and ch not in ("\n", "\r", "\t"):
            score -= 4
    return score


def _decode_japanese(raw: bytes) -> tuple[str, str] | None:
    if b"\x1b$" in raw or b"\x1b(" in raw:
        for enc in (
            "iso2022_jp",
            "iso2022_jp_2",
            "iso2022_jp_2004",
            "iso2022_jp_ext",
        ):
            try:
                return raw.decode(enc), enc
            except UnicodeDecodeError:
                continue

    candidates: list[tuple[int, str, str]] = []
    for enc in ("shift_jis", "cp932", "euc_jp", "euc_jis_2004"):
        try:
            decoded = raw.decode(enc)
        except UnicodeDecodeError:
            continue
        candidates.append((_japanese_script_score(decoded), enc, decoded))

    if not candidates:
        return None
    # Stable sort by score descending so shift_jis wins ties over cp932.
    best_score, best_enc, best_text = max(candidates, key=lambda item: item[0])
    if best_score >= 0:
        return best_text, best_enc
    return candidates[0][2], candidates[0][1]


def _language_encodings(
    alpha3: str, script: str | None, country: str | None
) -> list[str]:
    if alpha3 == "zho":
        if script == "Hant" or country in ("TW", "HK", "MO"):
            return [
                "big5hkscs",
                "big5",
                "cp950",
                "gb18030",
                "gbk",
                "cp936",
                "hz",
                "iso2022_jp_2",
            ]
        return [
            "gb18030",
            "gbk",
            "cp936",
            "gb2312",
            "big5hkscs",
            "big5",
            "cp950",
            "hz",
            "iso2022_jp_2",
        ]
    if alpha3 == "kor":
        return ["cp949", "euc_kr"]
    if alpha3 == "tha":
        return ["cp874", "tis-620"]
    if alpha3 in ("ara", "fas", "per"):
        return ["windows-1256", "iso-8859-6"]
    if alpha3 == "heb":
        return ["windows-1255", "iso-8859-8"]
    if alpha3 == "tur":
        return ["windows-1254", "iso-8859-9", "iso-8859-3"]
    if alpha3 in ("grc", "gre", "ell"):
        return ["windows-1253", "iso-8859-7", "mac_greek"]
    if alpha3 in (
        "pol",
        "cze",
        "ces",
        "slk",
        "slo",
        "slv",
        "hun",
        "bos",
        "hbs",
        "hrv",
        "rsb",
        "ron",
        "rum",
        "sqi",
        "alb",
    ):
        encodings = ["windows-1250", "iso-8859-2"]
        if alpha3 == "slv":
            encodings.append("iso-8859-4")
        elif alpha3 in ("sqi", "alb"):
            encodings.extend(["windows-1252", "iso-8859-15", "iso-8859-1"])
        return encodings
    if alpha3 in ("bul", "mkd", "mac", "rus", "ukr", "bel"):
        return ["windows-1251", "iso-8859-5", "koi8-r"]
    if alpha3 == "srp":
        if script == "Latn":
            return ["windows-1250", "iso-8859-2"]
        if script == "Cyrl":
            return ["windows-1251", "iso-8859-5"]
        return ["windows-1250", "windows-1251", "iso-8859-2", "iso-8859-5"]
    if alpha3 in ("lit", "lav", "est"):
        return ["windows-1257", "iso-8859-13", "iso-8859-4"]
    if alpha3 == "vie":
        return ["windows-1258"]
    return ["windows-1252", "iso-8859-15", "iso-8859-1"]


_ALPHA3_TO_CN_LANGUAGES: dict[str, frozenset[str]] = {
    "ara": frozenset({"Arabic"}),
    "bel": frozenset({"Russian", "Ukrainian"}),
    "bos": frozenset({"Croatian", "Serbian"}),
    "bul": frozenset({"Bulgarian"}),
    "ces": frozenset({"Czech"}),
    "cze": frozenset({"Czech"}),
    "dan": frozenset({"Danish"}),
    "deu": frozenset({"German"}),
    "dut": frozenset({"Dutch"}),
    "ell": frozenset({"Greek"}),
    "eng": frozenset({"English"}),
    "est": frozenset({"Estonian"}),
    "fas": frozenset({"Farsi"}),
    "fin": frozenset({"Finnish"}),
    "fra": frozenset({"French"}),
    "fre": frozenset({"French"}),
    "ger": frozenset({"German"}),
    "grc": frozenset({"Greek"}),
    "gre": frozenset({"Greek"}),
    "hbs": frozenset({"Croatian", "Serbian"}),
    "heb": frozenset({"Hebrew"}),
    "hin": frozenset({"Hindi"}),
    "hrv": frozenset({"Croatian"}),
    "hun": frozenset({"Hungarian"}),
    "ind": frozenset({"Indonesian"}),
    "ita": frozenset({"Italian"}),
    "jpn": frozenset({"Japanese"}),
    "kaz": frozenset({"Kazakh"}),
    "kor": frozenset({"Korean"}),
    "lit": frozenset({"Lithuanian"}),
    "mac": frozenset({"Bulgarian", "Serbian"}),
    "mkd": frozenset({"Bulgarian", "Serbian"}),
    "nld": frozenset({"Dutch"}),
    "nno": frozenset({"Norwegian"}),
    "nob": frozenset({"Norwegian"}),
    "nor": frozenset({"Norwegian"}),
    "per": frozenset({"Farsi"}),
    "pol": frozenset({"Polish"}),
    "por": frozenset({"Portuguese"}),
    "ron": frozenset({"Romanian"}),
    "rsb": frozenset({"Serbian", "Croatian"}),
    "rum": frozenset({"Romanian"}),
    "rus": frozenset({"Russian"}),
    "slk": frozenset({"Slovak"}),
    "slo": frozenset({"Slovak"}),
    "slv": frozenset({"Slovene"}),
    "spa": frozenset({"Spanish"}),
    "srp": frozenset({"Serbian", "Croatian"}),
    "swe": frozenset({"Swedish"}),
    "tam": frozenset({"Tamil"}),
    "tha": frozenset({"Thai"}),
    "tur": frozenset({"Turkish"}),
    "ukr": frozenset({"Ukrainian"}),
    "vie": frozenset({"Vietnamese"}),
    "zho": frozenset({"Chinese"}),
}


def _candidate_isolation_table(
    candidates: list[str], iana_name: Any, iana_supported: Any
) -> tuple[dict[str, tuple[int, str]], list[str]]:
    rank_by_norm: dict[str, tuple[int, str]] = {}
    iso_cands: list[str] = []
    for idx, enc in enumerate(candidates):
        key = _normalize_encoding_name(enc)
        if key and key not in rank_by_norm:
            rank_by_norm[key] = (idx, enc)
        iana = iana_name(enc, False)
        if iana and iana in iana_supported and iana not in iso_cands:
            iso_cands.append(iana)
    return rank_by_norm, iso_cands


def _match_candidate_rank(
    match: Any, rank_by_norm: dict[str, tuple[int, str]]
) -> tuple[int, str] | None:
    best_rank: tuple[int, str] | None = None
    for name in (match.encoding, *(match.could_be_from_charset or ())):
        hit = rank_by_norm.get(_normalize_encoding_name(name))
        if hit is not None and (best_rank is None or hit[0] < best_rank[0]):
            best_rank = hit
    return best_rank


def _language_mismatch(match: Any, expected_langs: frozenset[str] | None) -> int:
    if not expected_langs:
        return 0
    langs = getattr(match, "languages", None) or ()
    return 0 if any(lang in expected_langs for lang in langs) else 1


def _detect_candidate_encoding(
    raw: bytes, candidates: list[str], alpha3: str | None = None
) -> tuple[str, str] | None:
    """Disambiguate multi-candidate encodings using charset_normalizer isolation."""
    if len(candidates) <= 1:
        return None
    try:
        import charset_normalizer
        from charset_normalizer.constant import IANA_SUPPORTED
        from charset_normalizer.utils import iana_name

        rank_by_norm, iso_cands = _candidate_isolation_table(
            candidates, iana_name, IANA_SUPPORTED
        )
        if len(iso_cands) <= 1:
            return None
        matches = charset_normalizer.from_bytes(
            raw, cp_isolation=iso_cands, threshold=1.0
        )
    except Exception:
        return None

    expected_langs = _ALPHA3_TO_CN_LANGUAGES.get(alpha3 or "")
    scored: list[tuple[float, int, float, int, str]] = []
    for match in matches:
        ranked = _match_candidate_rank(match, rank_by_norm)
        if ranked is None:
            continue
        scored.append(
            (
                round(match.chaos, 4),
                _language_mismatch(match, expected_langs),
                -round(match.coherence, 4),
                ranked[0],
                ranked[1],
            )
        )
    scored.sort()
    for _chaos, _lang_miss, _neg_coh, _rank, enc in scored:
        try:
            return raw.decode(enc), enc
        except (LookupError, UnicodeDecodeError):
            continue
    return None


def _decode_for_language(raw: bytes, language: Any) -> tuple[str, str] | None:
    alpha3, script, country = _resolve_language_hint(language)
    if alpha3 is None:
        return None

    if alpha3 == "jpn":
        return _decode_japanese(raw)

    candidates = _language_encodings(alpha3, script, country)
    detected = _detect_candidate_encoding(raw, candidates, alpha3=alpha3)
    if detected is not None:
        return detected

    for enc in candidates:
        try:
            return raw.decode(enc), enc
        except (LookupError, UnicodeDecodeError):
            continue
    return None


def decode_subtitle_bytes(raw: bytes, language: Any = None) -> tuple[str, str]:
    """Decode subtitle bytes and return their original encoding when it is known.

    Checks BOMs, BOM-less UTF-16, and strict UTF-8 first. When those do not
    match and ``language`` names a known source language, uses language-aware
    encodings before falling back to ``charset_normalizer`` and ``cp1252``.
    """
    if not raw:
        return "", "utf-8"

    # BOM detection (check 4-byte UTF-32 BOMs before 2-byte UTF-16 BOMs).
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw[3:].decode("utf-8"), "utf-8-sig"
        except UnicodeDecodeError:
            raw = raw[3:]
    elif raw.startswith(b"\xff\xfe\x00\x00"):
        try:
            return raw[4:].decode("utf-32-le"), "utf-32-le"
        except UnicodeDecodeError:
            pass
    elif raw.startswith(b"\x00\x00\xfe\xff"):
        try:
            return raw[4:].decode("utf-32-be"), "utf-32-be"
        except UnicodeDecodeError:
            pass
    elif raw.startswith(b"\xff\xfe"):
        try:
            return raw[2:].decode("utf-16-le"), "utf-16-le"
        except UnicodeDecodeError:
            pass
    elif raw.startswith(b"\xfe\xff"):
        try:
            return raw[2:].decode("utf-16-be"), "utf-16-be"
        except UnicodeDecodeError:
            pass

    # BOM-less UTF-16 must be detected before UTF-8 and single-byte decoders,
    # because ASCII-only UTF-16 contains null bytes that decode cleanly as UTF-8.
    utf16 = _detect_bomless_utf16(raw)
    if utf16 is not None:
        return utf16

    # Try strict UTF-8.
    try:
        return raw.decode("utf-8").lstrip("\ufeff"), "utf-8"
    except UnicodeDecodeError:
        pass

    # Language-aware decoding avoids single-byte misdetections (such as
    # charset_normalizer reading Windows-1252 French as cp1257 or cp1250).
    if language is not None:
        decoded = _decode_for_language(raw, language)
        if decoded is not None:
            return decoded[0].lstrip("\ufeff"), decoded[1]

    # charset_normalizer for unknown/unspecified languages or unhandled scripts.
    try:
        import charset_normalizer

        result = charset_normalizer.from_bytes(raw).best()
        if result is not None:
            return str(result).lstrip("\ufeff"), result.encoding
    except Exception:
        pass

    # Fallback
    return raw.decode("cp1252", errors="replace"), "cp1252"
