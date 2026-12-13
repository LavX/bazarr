# coding=utf-8
"""Runtime, configuration, and supervised worker pool for the WhisperAI Plugin Hub plugin."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import http.client
import json
import logging
import math
import os
import re
import shutil
import socket
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from tempfile import mkdtemp
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence
from urllib.parse import urlsplit

from provider_hub.kinds import TRANSCRIBER, kind_of

logger = logging.getLogger(__name__)

WHISPER_PLUGIN_ID = "whisper"
LEGACY_WHISPER_PROVIDER_ID = "whisperai"

WRAPPED_KEY = "__bazarr_sdk_value__"
IN_DATA_KEY = "__bazarr_sdk_json_in_data__"

_DEFAULT_PORT_OF = {"http": 80, "https": 443}
DEFAULT_PORTS = frozenset({80, 443})
_PLUGIN_ID_RE = re.compile(r"\A[a-z0-9][a-z0-9_.-]{0,63}\Z")
_ENTRY_PART_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*\Z")
_CLASS_NAME_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")

DEFAULT_WHISPER_CONFIG: dict[str, Any] = {
    "api_mode": "local",
    "endpoint": "",
    "gpu_service_id": "",
    "model": "large-v3-turbo-q5_0",
    "custom_model_path": "",
    "threads": 0,
    "beam_size": 5,
    "audio_format": "flac",
    "vad_filter": True,
    "word_timestamps": False,
    "temperature": 0.0,
    "initial_prompt": "",
    "ffmpeg_path": "ffmpeg",
    "response_timeout_seconds": 30,
    "transcription_timeout_seconds": 3600,
    "pass_video_name": False,
}

_GPU_SERVICE_META: tuple[tuple[str, str, str], ...] = (
    ("whisper_gpu_cuda", "Whisper GPU (NVIDIA CUDA)", "whisper_gpu_cuda.v1"),
    (
        "whisper_gpu_vulkan",
        "Whisper GPU (AMD / Intel Vulkan)",
        "whisper_gpu_vulkan.v1",
    ),
)
_GPU_SERVICE_CAPABILITY = {pid: cap for pid, _name, cap in _GPU_SERVICE_META}
_WHISPER_GPU_ANY_CAPABILITY = "whisper_gpu.v1"

DEFAULT_GPU_CUDA_MODEL = "deepdml/faster-whisper-large-v3-turbo-ct2"
DEFAULT_GPU_VULKAN_MODEL = "handy-computer/whisper-large-v3-turbo-gguf"

_LEGACY_DEFAULT_ENDPOINT = "http://127.0.0.1:9000"
_WHISPER_SETTINGS_FILENAME = "whisper_settings.json"
_MAX_DIRECT_AUDIO_BYTES = 500 * 1024 * 1024
_MAX_RESPONSE_BYTES = 64 * 1024 * 1024
_STREAM_CHUNK_BYTES = 64 * 1024
_SRT_TIMECODE_RE = re.compile(
    r"\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}\s*-->\s*\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}"
)
_HEAVY_TRANSCRIBER_OPS = frozenset({"transcribe", "download_model"})

NON_SECRET_CONFIG_KEYS = frozenset(DEFAULT_WHISPER_CONFIG)
ALL_CONFIG_KEYS = NON_SECRET_CONFIG_KEYS | frozenset({"api_key"})

_POOL_LOCK = threading.Lock()
_ACTIVE_SESSIONS: dict[str, Any] = {}
_WITHDRAWN_PLUGINS: set[str] = set()
_PLUGIN_OP_LOCKS_GUARD = threading.Lock()
_PLUGIN_OP_LOCKS: dict[str, threading.Lock] = {}
_SETTINGS_LOCK = threading.RLock()
_GPU_PREPARE_LOCK = threading.Lock()
_GPU_PREPARE_STATE: dict[str, dict[str, Any]] = {}
_GPU_PREPARE_CANCEL: dict[str, threading.Event] = {}

# Comprehensive ISO 639-2/T, ISO 639-2/B, Bazarr custom, and display-name mapping to ISO 639-1.
_WHISPER_LANGUAGE_ALIASES: dict[str, str] = {
    # ISO 639-2/T (terminological)
    "afr": "af",
    "amh": "am",
    "ara": "ar",
    "asm": "as",
    "aze": "az",
    "bak": "ba",
    "bel": "be",
    "ben": "bn",
    "bod": "bo",
    "bos": "bs",
    "bre": "br",
    "bul": "bg",
    "cat": "ca",
    "ces": "cs",
    "cos": "co",
    "cym": "cy",
    "dan": "da",
    "deu": "de",
    "ell": "el",
    "eng": "en",
    "epo": "eo",
    "est": "et",
    "eus": "eu",
    "fao": "fo",
    "fas": "fa",
    "fin": "fi",
    "fra": "fr",
    "fry": "fy",
    "gla": "gd",
    "gle": "ga",
    "glg": "gl",
    "guj": "gu",
    "hat": "ht",
    "hau": "ha",
    "heb": "he",
    "hin": "hi",
    "hrv": "hr",
    "hun": "hu",
    "hye": "hy",
    "ind": "id",
    "isl": "is",
    "ita": "it",
    "jav": "jv",
    "jpn": "ja",
    "kan": "kn",
    "kat": "ka",
    "kaz": "kk",
    "khm": "km",
    "kor": "ko",
    "lao": "lo",
    "lat": "la",
    "lav": "lv",
    "lin": "ln",
    "lit": "lt",
    "ltz": "lb",
    "mal": "ml",
    "mar": "mr",
    "mkd": "mk",
    "mlg": "mg",
    "mlt": "mt",
    "mon": "mn",
    "mri": "mi",
    "msa": "ms",
    "mya": "my",
    "nep": "ne",
    "nld": "nl",
    "nno": "nn",
    "nob": "no",
    "nor": "no",
    "oci": "oc",
    "pan": "pa",
    "pol": "pl",
    "por": "pt",
    "pus": "ps",
    "ron": "ro",
    "rus": "ru",
    "san": "sa",
    "sin": "si",
    "slk": "sk",
    "slv": "sl",
    "sna": "sn",
    "snd": "sd",
    "som": "so",
    "spa": "es",
    "sqi": "sq",
    "srp": "sr",
    "sun": "su",
    "swa": "sw",
    "swe": "sv",
    "tam": "ta",
    "tat": "tt",
    "tel": "te",
    "tgk": "tg",
    "tgl": "tl",
    "tha": "th",
    "tuk": "tk",
    "tur": "tr",
    "ukr": "uk",
    "urd": "ur",
    "uzb": "uz",
    "vie": "vi",
    "wol": "wo",
    "xho": "xh",
    "yid": "yi",
    "yor": "yo",
    "zho": "zh",
    "zul": "zu",
    # ISO 639-2/B (bibliographic) and legacy ISO 639-1/2 codes
    "alb": "sq",
    "arm": "hy",
    "baq": "eu",
    "bur": "my",
    "chi": "zh",
    "cze": "cs",
    "dut": "nl",
    "fre": "fr",
    "geo": "ka",
    "ger": "de",
    "gre": "el",
    "ice": "is",
    "mac": "mk",
    "mao": "mi",
    "may": "ms",
    "mol": "ro",
    "per": "fa",
    "rum": "ro",
    "scc": "sr",
    "scr": "hr",
    "slo": "sk",
    "tib": "bo",
    "wel": "cy",
    "in": "id",
    "iw": "he",
    "ji": "yi",
    "jw": "jv",
    # Bazarr custom codes and regional aliases
    "pob": "pt",
    "pb": "pt",
    "pt-br": "pt",
    "pt_br": "pt",
    "zht": "zh",
    "zhe": "zh",
    "zt": "zh",
    "zh-cn": "zh",
    "zh-tw": "zh",
    "zh-hk": "zh",
    "spl": "es",
    "mx": "es",
    "ea": "es",
    "es-mx": "es",
    "es-la": "es",
    "nb": "no",
    "fil": "tl",
    # English display names
    "afrikaans": "af",
    "albanian": "sq",
    "amharic": "am",
    "arabic": "ar",
    "armenian": "hy",
    "assamese": "as",
    "azerbaijani": "az",
    "bashkir": "ba",
    "basque": "eu",
    "belarusian": "be",
    "bengali": "bn",
    "bosnian": "bs",
    "brazilian portuguese": "pt",
    "breton": "br",
    "bulgarian": "bg",
    "burmese": "my",
    "cantonese": "zh",
    "catalan": "ca",
    "chinese": "zh",
    "chinese simplified": "zh",
    "chinese traditional": "zh",
    "croatian": "hr",
    "czech": "cs",
    "danish": "da",
    "dutch": "nl",
    "english": "en",
    "esperanto": "eo",
    "estonian": "et",
    "faroese": "fo",
    "farsi": "fa",
    "filipino": "tl",
    "finnish": "fi",
    "french": "fr",
    "galician": "gl",
    "georgian": "ka",
    "german": "de",
    "greek": "el",
    "modern greek": "el",
    "gujarati": "gu",
    "haitian creole": "ht",
    "hausa": "ha",
    "hebrew": "he",
    "hindi": "hi",
    "hungarian": "hu",
    "icelandic": "is",
    "indonesian": "id",
    "irish": "ga",
    "italian": "it",
    "japanese": "ja",
    "javanese": "jv",
    "kannada": "kn",
    "kazakh": "kk",
    "khmer": "km",
    "korean": "ko",
    "latin": "la",
    "latin american spanish": "es",
    "latin spanish": "es",
    "latvian": "lv",
    "lithuanian": "lt",
    "luxembourgish": "lb",
    "macedonian": "mk",
    "malagasy": "mg",
    "malay": "ms",
    "malayalam": "ml",
    "maltese": "mt",
    "mandarin": "zh",
    "maori": "mi",
    "marathi": "mr",
    "mongolian": "mn",
    "nepali": "ne",
    "norwegian": "no",
    "norwegian bokmal": "no",
    "norwegian nynorsk": "nn",
    "occitan": "oc",
    "pashto": "ps",
    "persian": "fa",
    "polish": "pl",
    "portuguese": "pt",
    "punjabi": "pa",
    "romanian": "ro",
    "russian": "ru",
    "sanskrit": "sa",
    "serbian": "sr",
    "shona": "sn",
    "sindhi": "sd",
    "sinhala": "si",
    "slovak": "sk",
    "slovenian": "sl",
    "somali": "so",
    "spanish": "es",
    "sundanese": "su",
    "swahili": "sw",
    "swedish": "sv",
    "tagalog": "tl",
    "tajik": "tg",
    "tamil": "ta",
    "tatar": "tt",
    "telugu": "te",
    "thai": "th",
    "tibetan": "bo",
    "turkish": "tr",
    "turkmen": "tk",
    "ukrainian": "uk",
    "urdu": "ur",
    "uzbek": "uz",
    "vietnamese": "vi",
    "welsh": "cy",
    "yiddish": "yi",
    "yoruba": "yo",
    "zulu": "zu",
}

_DIRECT_AUDIO_FORMATS: dict[str, tuple[str, str, list[str]]] = {
    "flac": ("audio.flac", "audio/flac", ["-f", "flac", "-acodec", "flac"]),
    "wav": ("audio.wav", "audio/wav", ["-f", "wav", "-acodec", "pcm_s16le"]),
    "mp3": (
        "audio.mp3",
        "audio/mpeg",
        ["-f", "mp3", "-acodec", "libmp3lame", "-b:a", "64k"],
    ),
    "ogg": (
        "audio.ogg",
        "audio/ogg",
        ["-f", "ogg", "-acodec", "libopus", "-b:a", "48k"],
    ),
}


class WhisperRuntimeError(RuntimeError):
    """Raised when a WhisperAI transcriber worker call fails."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "internal",
        status_code: int = 502,
        field_errors: dict[str, str] | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code
        self.field_errors = dict(field_errors or {})


@dataclass(frozen=True)
class ResolvedTranscriber:
    plugin_id: str
    interpreter: Path
    bundle: Path
    entry: str
    manifest: Mapping[str, Any]
    data_key: str | None = None


def _sdk_root() -> Path:
    return Path(__file__).resolve().parents[1] / "provider_hub" / "sdk_dist"


def _ports_of(origins: Iterable[str]) -> frozenset[int]:
    ports: set[int] = set()
    for origin in origins:
        try:
            parts = urlsplit(str(origin))
            scheme = parts.scheme.lower()
            port = parts.port or _DEFAULT_PORT_OF.get(scheme)
        except ValueError:
            continue
        if (
            scheme in _DEFAULT_PORT_OF
            and parts.hostname
            and port
            and 1 <= port <= 65535
        ):
            ports.add(port)
    return frozenset(ports)


def _load_installations() -> dict[str, Any]:
    try:
        from provider_hub import state as hub_state

        raw = hub_state.load_state()
        installations = raw.get("installations")
        return installations if isinstance(installations, dict) else {}
    except Exception:
        return {}


def whisper_installation(plugin_id: str = WHISPER_PLUGIN_ID) -> dict[str, Any] | None:
    """Return the installed transcriber plugin row (preferring ``whisper``)."""
    installations = _load_installations()
    direct = installations.get(plugin_id)
    if (
        isinstance(direct, dict)
        and kind_of(direct) == TRANSCRIBER
        and direct.get("state") != "removed"
    ):
        return direct
    for candidate_id in sorted(installations):
        row = installations[candidate_id]
        if (
            isinstance(row, dict)
            and kind_of(row) == TRANSCRIBER
            and row.get("state") != "removed"
        ):
            return row
    return None


def whisper_gpu_service_installation(
    preferred_id: str | None = None,
) -> dict[str, Any] | None:
    """Return an installed managed Whisper GPU service plugin row, if any."""
    installations = _load_installations()
    ordered = (
        [preferred_id]
        if preferred_id and preferred_id in _GPU_SERVICE_CAPABILITY
        else [pid for pid, _name, _cap in _GPU_SERVICE_META]
    )
    for service_id in ordered:
        row = installations.get(service_id)
        if isinstance(row, dict) and row.get("state") != "removed":
            return row
    return None


def _config_owner_installation() -> dict[str, Any] | None:
    """Return the active WhisperAI installation (live transcriber, live GPU service, or installed fallback)."""
    transcriber = whisper_installation()
    if _is_installation_live(transcriber):
        return transcriber
    for service_id, _name, _cap in _GPU_SERVICE_META:
        row = whisper_gpu_service_installation(service_id)
        if _is_installation_live(row):
            return row
    return transcriber or whisper_gpu_service_installation()


def whisper_plugin_installed() -> bool:
    """True when either the WhisperAI transcriber or a Whisper GPU service plugin is installed."""
    return _config_owner_installation() is not None


def _default_gpu_model(service_id: str | None) -> str:
    return (
        DEFAULT_GPU_VULKAN_MODEL
        if str(service_id or "").strip().lower() == "whisper_gpu_vulkan"
        else DEFAULT_GPU_CUDA_MODEL
    )


def _is_installation_live(row: Mapping[str, Any] | None) -> bool:
    if not isinstance(row, Mapping):
        return False
    pid = str(row.get("provider_id") or "")
    if pid and pid in _WITHDRAWN_PLUGINS:
        return False
    return bool(
        row.get("enabled", True)
        and row.get("active_version")
        and row.get("state") == "active"
        and not row.get("revoked")
        and not row.get("blocked")
    )


def _default_config_for_installation(installation: Mapping[str, Any]) -> dict[str, Any]:
    base = dict(DEFAULT_WHISPER_CONFIG)
    if kind_of(installation) != TRANSCRIBER:
        service_id = str(installation.get("provider_id") or "").strip().lower()
        base["api_mode"] = "managed_gpu"
        base["gpu_service_id"] = (
            service_id if service_id in _GPU_SERVICE_CAPABILITY else ""
        )
        base["model"] = _default_gpu_model(service_id)
    return base


def _whisper_settings_path() -> Path:
    from app.get_args import args

    return Path(args.config_dir) / _WHISPER_SETTINGS_FILENAME


def _encrypt_api_key(plaintext: str) -> str:
    from secret_store.crypto import encrypt_secret, is_encrypted, persist_master_key
    from secret_store.scrub import add_runtime_secret_values

    cleaned = plaintext.strip()
    if not cleaned:
        return ""
    if is_encrypted(cleaned):
        return cleaned
    persist_master_key()
    encrypted = encrypt_secret(cleaned)
    if not encrypted or not is_encrypted(encrypted):
        raise WhisperRuntimeError(
            "Unable to encrypt WhisperAI API key for storage.",
            code="internal",
            status_code=500,
        )
    add_runtime_secret_values([cleaned])
    return encrypted


def _decrypt_api_key(stored_value: Any) -> str:
    if not isinstance(stored_value, str) or not stored_value.strip():
        return ""
    from secret_store.crypto import decrypt_secret
    from secret_store.scrub import add_runtime_secret_values

    plaintext = decrypt_secret(stored_value.strip())
    cleaned = str(plaintext or "").strip()
    if cleaned:
        add_runtime_secret_values([cleaned])
    return cleaned


def _write_canonical_settings(data: Mapping[str, Any]) -> None:
    payload = json.dumps(dict(data), indent=2, sort_keys=True).encode("utf-8")
    with _SETTINGS_LOCK:
        path = _whisper_settings_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
        fd = os.open(
            os.fspath(tmp_path),
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            0o600,
        )
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            if os.name != "nt":
                os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, path)
            if os.name != "nt":
                os.chmod(path, 0o600)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise


def _extract_plugin_row_config(
    row: Mapping[str, Any], raw_state: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    raw_cfg = row.get("config")
    effective: dict[str, Any] = {}
    if isinstance(raw_cfg, Mapping) and raw_cfg:
        try:
            from provider_hub import service as hub_service
            from provider_hub import state as hub_state

            state_doc = raw_state if raw_state is not None else hub_state.load_state()
            eff, _ = hub_service._effective_installation_config(
                dict(row), dict(state_doc) if state_doc is not None else None
            )
            if isinstance(eff, Mapping):
                effective = dict(eff)
        except Exception:
            effective = dict(raw_cfg)
    extracted: dict[str, Any] = {}
    for key, val in effective.items():
        if key not in ALL_CONFIG_KEYS or val is None:
            continue
        if key == "api_key":
            try:
                plain = _decrypt_api_key(val)
            except Exception:
                plain = ""
            if plain:
                extracted["api_key"] = plain
        else:
            try:
                part = _sanitize_config_patch({key: val})
                if key in part:
                    extracted[key] = part[key]
            except ValueError:
                continue
    return extracted


def _auto_migrate_canonical_settings(
    installations: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    rows = installations if installations is not None else _load_installations()
    if not rows:
        return {}
    candidate_ids = [
        WHISPER_PLUGIN_ID,
        *(pid for pid, _name, _cap in _GPU_SERVICE_META),
        LEGACY_WHISPER_PROVIDER_ID,
    ]
    raw_state = {"installations": rows}
    migrated: dict[str, Any] = {}
    for cid in candidate_ids:
        row = rows.get(cid)
        if not isinstance(row, Mapping) or row.get("state") == "removed":
            continue
        extracted = _extract_plugin_row_config(row, raw_state=raw_state)
        if extracted:
            if cid == LEGACY_WHISPER_PROVIDER_ID and extracted.get("endpoint"):
                extracted.setdefault("api_mode", "whisper_asr")
            migrated = extracted
            break
    if not migrated:
        return {}
    to_store = dict(migrated)
    raw_key = to_store.pop("api_key", "")
    if isinstance(raw_key, str) and raw_key.strip():
        try:
            to_store["api_key"] = _encrypt_api_key(raw_key)
        except Exception:
            logger.warning(
                "Could not encrypt migrated WhisperAI API key; omitting from store",
                exc_info=True,
            )
    try:
        _write_canonical_settings(to_store)
    except OSError:
        logger.debug(
            "Could not persist auto-migrated WhisperAI settings file", exc_info=True
        )
    return to_store


def _load_canonical_settings(
    installations: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    with _SETTINGS_LOCK:
        try:
            path = _whisper_settings_path()
        except Exception:
            return {}
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                return dict(raw) if isinstance(raw, dict) else {}
            except (OSError, ValueError):
                logger.warning(
                    "Could not read canonical WhisperAI settings at %s",
                    path,
                    exc_info=True,
                )
                return {}
        return _auto_migrate_canonical_settings(installations=installations)


def _effective_config_and_secrets(
    installation: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, str]]:
    merged = (
        _default_config_for_installation(installation)
        if installation is not None
        else dict(DEFAULT_WHISPER_CONFIG)
    )
    stored = _load_canonical_settings()
    secrets: dict[str, str] = {}
    for key, value in stored.items():
        if key == "api_key":
            try:
                plain = _decrypt_api_key(value)
            except Exception:
                logger.warning(
                    "Could not decrypt stored WhisperAI API key", exc_info=True
                )
                plain = ""
            if plain:
                secrets["api_key"] = plain
        elif key in NON_SECRET_CONFIG_KEYS and value is not None:
            merged[key] = value
    return merged, secrets


def _api_key_configured(installation: Mapping[str, Any] | None) -> bool:
    stored = _load_canonical_settings()
    raw_val = stored.get("api_key")
    if isinstance(raw_val, str) and raw_val.strip():
        return True
    if installation is not None:
        try:
            _, secrets = _effective_config_and_secrets(installation)
            return bool(secrets.get("api_key"))
        except Exception:
            return False
    return False


def _normalize_whisper_language(code: str | None) -> str:
    """Normalize ISO 639-2/T, ISO 639-2/B, Bazarr custom codes, or names to ISO 639-1."""
    if not isinstance(code, str):
        return ""
    raw = code.strip().lower()
    if not raw:
        return ""
    # Strip Bazarr modifiers like "eng:hi" or "eng:forced".
    raw = raw.split(":", 1)[0].strip()
    if not raw or raw in {"auto", "none", "und", "unknown"}:
        return ""
    # Normalize spaces for multi-word names.
    collapsed = " ".join(raw.split())
    if collapsed in _WHISPER_LANGUAGE_ALIASES:
        return _WHISPER_LANGUAGE_ALIASES[collapsed]
    # Try primary subtag for BCP-47 / locale tags like "en-US", "pt_BR", "zh-Hans".
    if "-" in collapsed or "_" in collapsed:
        primary = re.split(r"[-_]", collapsed, maxsplit=1)[0].strip()
        if primary in _WHISPER_LANGUAGE_ALIASES:
            return _WHISPER_LANGUAGE_ALIASES[primary]
        if len(primary) == 2 and primary.isalpha():
            return primary
    if len(collapsed) == 2 and collapsed.isalpha():
        return collapsed
    # Fallback to Bazarr's loaded language table if initialized.
    try:
        from languages import get_languages as bazarr_langs

        if len(collapsed) == 3 and collapsed.isalpha():
            found = bazarr_langs.alpha2_from_alpha3(collapsed)
            if isinstance(found, str) and found.strip():
                norm = found.strip().lower()
                return _WHISPER_LANGUAGE_ALIASES.get(norm, norm[:2])
        found_by_name = bazarr_langs.alpha2_from_language(code.strip())
        if isinstance(found_by_name, str) and found_by_name.strip():
            norm = found_by_name.strip().lower()
            return _WHISPER_LANGUAGE_ALIASES.get(norm, norm[:2])
    except Exception:
        pass
    # Fallback to pycountry (handles all ISO 639-2/T, ISO 639-2/B, and official names).
    try:
        import pycountry

        match = None
        if len(collapsed) == 3 and collapsed.isalpha():
            match = pycountry.languages.get(alpha_3=collapsed)
            if match is None:
                match = pycountry.languages.get(bibliographic=collapsed)
        if match is None:
            match = pycountry.languages.get(name=code.strip())
        if match is None:
            for lang_obj in pycountry.languages:
                name_val = getattr(lang_obj, "name", "")
                if isinstance(name_val, str) and name_val.lower() == collapsed:
                    match = lang_obj
                    break
        if match is not None and hasattr(match, "alpha_2"):
            a2 = str(match.alpha_2).strip().lower()
            if len(a2) == 2 and a2.isalpha():
                return _WHISPER_LANGUAGE_ALIASES.get(a2, a2)
    except Exception:
        pass
    # Fallback to babelfish / subzero if available.
    try:
        from babelfish import Language as BabelLanguage

        if len(collapsed) == 3 and collapsed.isalpha():
            bl = BabelLanguage(collapsed)
            a2 = getattr(bl, "alpha2", None)
            if isinstance(a2, str) and len(a2) == 2:
                return _WHISPER_LANGUAGE_ALIASES.get(a2.lower(), a2.lower())
    except Exception:
        pass
    return ""


def _origin_of(url: str | None) -> tuple[str, str, int] | None:
    text = str(url or "").strip()
    if not text:
        return None
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme not in _DEFAULT_PORT_OF or not host:
        return None
    port = parts.port or _DEFAULT_PORT_OF[scheme]
    return (scheme, host, int(port))


def _resolve_safe_ffmpeg(configured: str | None) -> str:
    """Resolve a vetted ffmpeg executable; never execute arbitrary host binaries."""
    raw = str(configured or "").strip()
    if "\x00" in raw:
        raise WhisperRuntimeError(
            "Invalid ffmpeg_path configuration.",
            code="invalid_config",
            status_code=400,
        )
    if not raw or raw.lower() in {"ffmpeg", "ffmpeg.exe"}:
        resolved_bin: str | None = None
        try:
            from utilities.binaries import get_binary

            candidate = get_binary("ffmpeg")
            if isinstance(candidate, str) and candidate.strip():
                resolved_bin = candidate.strip()
        except Exception:
            resolved_bin = None
        if not resolved_bin:
            resolved_bin = shutil.which("ffmpeg")
        if not resolved_bin:
            raise WhisperRuntimeError(
                "ffmpeg executable was not found on this host.",
                code="unavailable",
                status_code=503,
            )
        return resolved_bin

    path = Path(raw)
    if not path.is_absolute() or path.name.lower() not in {"ffmpeg", "ffmpeg.exe"}:
        raise WhisperRuntimeError(
            "ffmpeg_path must be 'ffmpeg' or an absolute path to an ffmpeg executable.",
            code="invalid_config",
            status_code=400,
        )
    try:
        resolved = path.resolve(strict=True)
        st = resolved.stat()
    except OSError as exc:
        raise WhisperRuntimeError(
            f"Configured ffmpeg_path does not exist: {raw}",
            code="invalid_config",
            status_code=400,
        ) from exc
    if (
        resolved.name.lower() not in {"ffmpeg", "ffmpeg.exe"}
        or not stat.S_ISREG(st.st_mode)
        or not os.access(resolved, os.X_OK)
    ):
        raise WhisperRuntimeError(
            "Configured ffmpeg_path must resolve to an executable ffmpeg binary.",
            code="invalid_config",
            status_code=400,
        )
    return os.fspath(resolved)


def _resolve_safe_ffprobe(ffmpeg_exe: str) -> str | None:
    """Resolve a vetted ffprobe executable paired with ffmpeg."""
    try:
        ff_path = Path(ffmpeg_exe)
        probe_name = (
            "ffprobe.exe" if ff_path.name.lower().endswith(".exe") else "ffprobe"
        )
        sibling = ff_path.parent / probe_name
        if sibling.exists():
            resolved = sibling.resolve(strict=True)
            st = resolved.stat()
            if (
                resolved.name.lower() in {"ffprobe", "ffprobe.exe"}
                and stat.S_ISREG(st.st_mode)
                and os.access(resolved, os.X_OK)
            ):
                return os.fspath(resolved)
    except OSError:
        pass
    try:
        from utilities.binaries import get_binary

        candidate = get_binary("ffprobe")
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    except Exception:
        pass
    return shutil.which("ffprobe")


def _friendly_gpu_error(exc: Exception, service_id: str) -> str:
    raw = str(exc) or type(exc).__name__
    lower = raw.lower()
    if "could not select device driver" in lower or (
        "nvidia" in lower and ("driver" in lower or "runtime" in lower)
    ):
        return (
            "Docker on this host does not have the NVIDIA Container Toolkit runtime enabled. "
            "Configure nvidia-container-toolkit on the Docker host, or install 'Whisper GPU (AMD / Intel Vulkan)' "
            "which works via /dev/dri with standard runc."
        )
    if "/dev/dri" in lower and ("no such file" in lower or "not found" in lower):
        return (
            "Host GPU render device /dev/dri was not found. Verify AMD or Intel GPU drivers "
            "are loaded on the host."
        )
    if service_id == "whisper_gpu_cuda" and "not available" in lower:
        return raw
    return raw


def _inspect_gpu_image_present(
    row: Mapping[str, Any] | None, docker_client: Any | None
) -> bool | None:
    if not isinstance(row, Mapping) or docker_client is None:
        return None
    manifest = row.get("manifest")
    if not isinstance(manifest, Mapping):
        return None
    runtime = manifest.get("runtime")
    if not isinstance(runtime, Mapping):
        return None
    image = str(runtime.get("image") or "").strip()
    digest = str(runtime.get("index_digest") or "").strip()
    if not image or not digest:
        return None
    from provider_hub.runtime.docker_api import DockerNotFound

    try:
        docker_client.inspect_image(f"{image}@{digest}")
        return True
    except DockerNotFound:
        return False
    except Exception:
        return None


def _default_prepare_entry(
    service_id: str, image_present: bool | None
) -> dict[str, Any]:
    return {
        "service_id": service_id,
        "phase": "idle",
        "image_present": image_present,
        "downloaded_bytes": 0,
        "total_bytes": 0,
        "percent": 100 if image_present else None,
        "layers_done": 0,
        "layers_total": 0,
        "message": (
            "Container image is cached locally and ready to start."
            if image_present
            else "Container image has not been pulled yet."
        ),
        "error": "",
        "updated_at": 0.0,
    }


def _set_gpu_prepare_state(
    service_id: str,
    *,
    owner: threading.Event | None = None,
    **updates: Any,
) -> dict[str, Any]:
    with _GPU_PREPARE_LOCK:
        if owner is not None and _GPU_PREPARE_CANCEL.get(service_id) is not owner:
            return dict(_GPU_PREPARE_STATE.get(service_id) or {})
        cur = dict(
            _GPU_PREPARE_STATE.get(service_id)
            or _default_prepare_entry(service_id, None)
        )
        cur.update(updates)
        if cur.get("phase") == "error" and "percent" not in updates:
            cur["percent"] = None
        cur["updated_at"] = time.time()
        _GPU_PREPARE_STATE[service_id] = cur
        return dict(cur)


def _invalidate_gpu_prepare_state(
    service_id: str,
    *,
    cancel: bool = False,
    owner: threading.Event | None = None,
) -> None:
    with _GPU_PREPARE_LOCK:
        if owner is not None and _GPU_PREPARE_CANCEL.get(service_id) is not owner:
            return
        if cancel or owner is not None:
            ev = _GPU_PREPARE_CANCEL.pop(service_id, None)
            if cancel and ev is not None:
                ev.set()
        _GPU_PREPARE_STATE.pop(service_id, None)


def _format_bytes_human(num: int) -> str:
    if num >= 1024 * 1024 * 1024:
        return f"{num / (1024 * 1024 * 1024):.2f} GB"
    if num >= 1024 * 1024:
        return f"{num / (1024 * 1024):.0f} MB"
    if num >= 1024:
        return f"{num / 1024:.0f} KB"
    return f"{num} B"


def whisper_gpu_services_status(
    include_image_inspect: bool = False,
) -> dict[str, Any]:
    """Return install/runtime/image-pull state for managed GPU container service plugins."""
    installations = _load_installations()
    docker_client = None
    try:
        from provider_hub import leases as hub_leases
        from provider_hub.runtime import docker_api as hub_docker
        from provider_hub.runtime import oci as hub_oci

        host_check = hub_oci.offer_status()
        containers_available = bool(host_check.available)
        containers_reason = str(host_check.reason or "")
        if include_image_inspect and containers_available:
            endpoint = hub_docker.endpoint_from_env(os.environ)
            if endpoint is not None:
                docker_client = hub_docker.DockerClient(endpoint)
    except Exception:
        hub_leases = None
        containers_available = False
        containers_reason = "Managed containers are unavailable on this host."

    services: list[dict[str, Any]] = []
    for service_id, display_name, capability in _GPU_SERVICE_META:
        row = installations.get(service_id)
        installed = isinstance(row, dict) and row.get("state") != "removed"
        enabled = bool(row.get("enabled", True)) if isinstance(row, dict) else False
        active = bool(
            installed
            and isinstance(row, dict)
            and row.get("active_version")
            and row.get("state") == "active"
            and not row.get("revoked")
            and not row.get("blocked")
            and service_id not in _WITHDRAWN_PLUGINS
        )
        version = (
            row.get("active_version") or row.get("staged_version")
            if isinstance(row, dict)
            else None
        )
        registered = bool(
            hub_leases is not None
            and active
            and enabled
            and hub_leases.managed_service_for(capability, installations=installations)
            is not None
        )
        image_present = (
            _inspect_gpu_image_present(row, docker_client)
            if include_image_inspect and installed and containers_available
            else None
        )
        with _GPU_PREPARE_LOCK:
            if not installed or not enabled or not active:
                ev = _GPU_PREPARE_CANCEL.pop(service_id, None)
                if ev is not None:
                    ev.set()
                _GPU_PREPARE_STATE.pop(service_id, None)
                cached = None
            else:
                cached = _GPU_PREPARE_STATE.get(service_id)
                if (
                    image_present is False
                    and cached is not None
                    and cached.get("phase") != "pulling"
                ):
                    _GPU_PREPARE_STATE.pop(service_id, None)
                    cached = None
            prepare = (
                dict(cached)
                if cached is not None
                else _default_prepare_entry(service_id, image_present)
            )
        if image_present is None and prepare.get("image_present") is not None:
            image_present = prepare.get("image_present")
        elif image_present is not None:
            prepare["image_present"] = image_present
            if prepare["phase"] == "idle":
                prepare["percent"] = 100 if image_present else None
                prepare["message"] = (
                    "Container image is cached locally and ready to start."
                    if image_present
                    else "Container image has not been pulled yet."
                )
        services.append(
            {
                "id": service_id,
                "name": display_name,
                "capability": capability,
                "installed": installed,
                "enabled": enabled,
                "active": active,
                "ready": registered,
                "image_present": image_present,
                "prepare": prepare,
                "version": version,
            }
        )
    return {
        "managed_containers_available": containers_available,
        "managed_containers_reason": containers_reason,
        "gpu_services": services,
    }


def get_whisper_gpu_status(service_id: str | None = None) -> dict[str, Any]:
    """Return live GPU container image-pull and startup status."""
    status = whisper_gpu_services_status(include_image_inspect=True)
    target_id = str(service_id or "").strip().lower()
    if target_id:
        for svc in status["gpu_services"]:
            if svc["id"] == target_id:
                return {**status, "selected": svc}
    return status


def _resolve_target_gpu_service_id(preferred_id: str | None = None) -> str:
    preferred = str(preferred_id or "").strip().lower()
    if preferred:
        if preferred not in _GPU_SERVICE_CAPABILITY:
            raise WhisperRuntimeError(
                f"Unknown GPU service plugin: {preferred}",
                code="invalid_config",
                status_code=400,
            )
        return preferred
    status = whisper_gpu_services_status()
    for svc in status["gpu_services"]:
        if svc["installed"] and svc["enabled"] and svc["active"]:
            return str(svc["id"])
    raise WhisperRuntimeError(
        "No managed GPU Whisper service plugin is installed. Install 'Whisper GPU (NVIDIA CUDA)' or "
        "'Whisper GPU (AMD / Intel Vulkan)' in Plugin Hub.",
        code="unavailable",
        status_code=503,
    )


def prepare_whisper_gpu_service(service_id: str | None = None) -> dict[str, Any]:
    """Start an asynchronous GPU container image pull + startup job with live progress."""
    sid = _resolve_target_gpu_service_id(service_id)
    status = whisper_gpu_services_status()
    if not status["managed_containers_available"]:
        reason = (
            status["managed_containers_reason"]
            or "Enable BAZARR_MANAGED_CONTAINERS=true with Docker access."
        )
        raise WhisperRuntimeError(
            f"Managed GPU containers are not available on this host: {reason}",
            code="unavailable",
            status_code=503,
        )

    installations = _load_installations()
    row = installations.get(sid)
    if not _is_installation_live(row):
        raise WhisperRuntimeError(
            f"GPU service plugin '{sid}' is not installed and active in Plugin Hub.",
            code="unavailable",
            status_code=503,
        )
    assert isinstance(row, Mapping)
    manifest = row.get("manifest")
    runtime_cfg = manifest.get("runtime") if isinstance(manifest, Mapping) else None
    image = str((runtime_cfg or {}).get("image") or "").strip()
    digest = str((runtime_cfg or {}).get("index_digest") or "").strip()
    if not image or not digest:
        raise WhisperRuntimeError(
            f"GPU service plugin '{sid}' manifest is missing OCI image metadata.",
            code="internal",
            status_code=500,
        )

    already_running = False
    cancel_event = threading.Event()
    with _GPU_PREPARE_LOCK:
        existing = _GPU_PREPARE_STATE.get(sid)
        if existing and existing.get("phase") in {"pulling", "starting"}:
            already_running = True
        else:
            prev_cancel = _GPU_PREPARE_CANCEL.get(sid)
            if prev_cancel is not None:
                prev_cancel.set()
            _GPU_PREPARE_CANCEL[sid] = cancel_event
            _GPU_PREPARE_STATE[sid] = {
                "service_id": sid,
                "phase": "pulling",
                "image_present": False,
                "downloaded_bytes": 0,
                "total_bytes": 0,
                "percent": 0,
                "layers_done": 0,
                "layers_total": 0,
                "message": f"Checking container image for {sid}...",
                "error": "",
                "updated_at": time.time(),
            }
    if already_running:
        return get_whisper_gpu_status(sid)

    def _run_prepare() -> None:
        from provider_hub.runtime import docker_api as hub_docker

        docker_cancelled_cls = getattr(hub_docker, "DockerCancelled", None)
        try:
            if cancel_event.is_set():
                return
            endpoint = hub_docker.endpoint_from_env(os.environ)
            if endpoint is None:
                raise WhisperRuntimeError(
                    "Docker socket is not reachable from Bazarr+.",
                    code="unavailable",
                    status_code=503,
                )
            client = hub_docker.DockerClient(endpoint)
            client.ping()
            if cancel_event.is_set():
                return
            present = _inspect_gpu_image_present(row, client)
            if not present:
                layers_cur: dict[str, int] = {}
                layers_tot: dict[str, int] = {}
                layers_done: set[str] = set()
                all_layers: set[str] = set()

                def _on_pull_event(event: dict[str, Any]) -> None:
                    if cancel_event.is_set():
                        return
                    layer_id = str(event.get("id") or "").strip()
                    st = str(event.get("status") or "").strip()
                    detail = event.get("progressDetail")
                    if layer_id:
                        all_layers.add(layer_id)
                    if st in ("Pull complete", "Already exists", "Download complete"):
                        if layer_id:
                            layers_done.add(layer_id)
                            if layer_id in layers_tot:
                                layers_cur[layer_id] = layers_tot[layer_id]
                    elif st == "Downloading" and isinstance(detail, Mapping):
                        cur = int(detail.get("current") or 0)
                        tot = int(detail.get("total") or 0)
                        if layer_id and tot > 0:
                            layers_cur[layer_id] = max(layers_cur.get(layer_id, 0), cur)
                            layers_tot[layer_id] = max(layers_tot.get(layer_id, 0), tot)
                    downloaded = sum(layers_cur.values())
                    total = sum(layers_tot.values())
                    if total > 0:
                        pct = min(99, int((downloaded * 100) / total))
                        msg = (
                            f"Pulling GPU image: {_format_bytes_human(downloaded)} / "
                            f"{_format_bytes_human(total)} ({pct}%)"
                        )
                    elif all_layers:
                        pct = min(
                            99,
                            int((len(layers_done) * 100) / max(1, len(all_layers))),
                        )
                        msg = f"{st or 'Pulling layers'} ({len(layers_done)}/{len(all_layers)} layers)..."
                    else:
                        pct = 0
                        msg = st or "Pulling GPU container image..."
                    _set_gpu_prepare_state(
                        sid,
                        owner=cancel_event,
                        phase="pulling",
                        image_present=False,
                        downloaded_bytes=downloaded,
                        total_bytes=total,
                        percent=pct,
                        layers_done=len(layers_done),
                        layers_total=len(all_layers),
                        message=msg,
                        error="",
                    )

                _set_gpu_prepare_state(
                    sid,
                    owner=cancel_event,
                    phase="pulling",
                    image_present=False,
                    percent=0,
                    message=f"Pulling {image} (first-time download can take several minutes)...",
                    error="",
                )
                client.pull_image(
                    image,
                    digest,
                    deadline=3600.0,
                    idle_timeout=300.0,
                    cancel=cancel_event,
                    on_progress=_on_pull_event,
                )

            if cancel_event.is_set() or not _is_installation_live(
                _load_installations().get(sid)
            ):
                _invalidate_gpu_prepare_state(sid, owner=cancel_event)
                return

            _set_gpu_prepare_state(
                sid,
                owner=cancel_event,
                phase="starting",
                image_present=True,
                percent=99,
                message="Starting isolated GPU container and waiting for health check...",
                error="",
            )
            with _open_managed_gpu_lease({"gpu_service_id": sid}) as lease:
                lease.url()
            if cancel_event.is_set() or not _is_installation_live(
                _load_installations().get(sid)
            ):
                _invalidate_gpu_prepare_state(sid, owner=cancel_event)
                return
            _set_gpu_prepare_state(
                sid,
                owner=cancel_event,
                phase="ready",
                image_present=True,
                percent=100,
                message="GPU container is running and healthy.",
                error="",
            )
        except Exception as exc:
            if cancel_event.is_set() or (
                docker_cancelled_cls is not None
                and isinstance(exc, docker_cancelled_cls)
            ):
                logger.info("GPU container prepare cancelled for %s", sid)
                _invalidate_gpu_prepare_state(sid, owner=cancel_event)
                return
            friendly = _friendly_gpu_error(exc, sid)
            logger.warning("GPU container prepare failed for %s: %s", sid, friendly)
            _set_gpu_prepare_state(
                sid,
                owner=cancel_event,
                phase="error",
                percent=None,
                message="GPU container setup failed.",
                error=friendly,
            )
        finally:
            with _GPU_PREPARE_LOCK:
                if _GPU_PREPARE_CANCEL.get(sid) is cancel_event:
                    _GPU_PREPARE_CANCEL.pop(sid, None)

    thread = threading.Thread(
        target=_run_prepare, name=f"whisper-gpu-prepare-{sid}", daemon=True
    )
    thread.start()
    return get_whisper_gpu_status(sid)


def _open_managed_gpu_lease(config: Mapping[str, Any]) -> Any:
    from provider_hub import leases as hub_leases

    preferred = str(config.get("gpu_service_id") or "").strip().lower()
    if preferred and preferred not in _GPU_SERVICE_CAPABILITY:
        raise WhisperRuntimeError(
            f"Unknown GPU service plugin: {preferred}",
            code="invalid_config",
            status_code=400,
        )
    capability = (
        _GPU_SERVICE_CAPABILITY[preferred] if preferred else _WHISPER_GPU_ANY_CAPABILITY
    )
    open_strict = getattr(hub_leases, "open_managed_strict", None)
    if callable(open_strict):
        try:
            lease = open_strict(capability, WHISPER_PLUGIN_ID)
        except WhisperRuntimeError:
            raise
        except Exception as exc:
            raise WhisperRuntimeError(
                _friendly_gpu_error(exc, preferred or "whisper_gpu"),
                code="unavailable",
                status_code=503,
            ) from exc
        if lease is not None:
            return lease
    else:
        service = hub_leases.managed_service_for(capability)
        if service is not None:
            try:
                if not service.ready():
                    raise WhisperRuntimeError(
                        f"GPU service '{service.service_id}' is currently unavailable.",
                        code="unavailable",
                        status_code=503,
                    )
                front_lease = service.open_lease()
                lease = hub_leases.ManagedLease(
                    capability, WHISPER_PLUGIN_ID, service.service_id, front_lease
                )
                with hub_leases._MANAGED_LOCK:
                    still = hub_leases._MANAGED.get(service.service_id) is service
                if not still:
                    lease.close()
                    raise WhisperRuntimeError(
                        f"GPU service '{service.service_id}' was detached while opening a lease.",
                        code="unavailable",
                        status_code=503,
                    )
                return lease
            except WhisperRuntimeError:
                raise
            except Exception as exc:
                raise WhisperRuntimeError(
                    _friendly_gpu_error(exc, service.service_id),
                    code="unavailable",
                    status_code=503,
                ) from exc

    status = whisper_gpu_services_status()
    if not status["managed_containers_available"]:
        reason = (
            status["managed_containers_reason"]
            or "Enable BAZARR_MANAGED_CONTAINERS=true with Docker access to run managed GPU containers."
        )
        raise WhisperRuntimeError(
            f"Managed GPU containers are not available on this host: {reason}",
            code="unavailable",
            status_code=503,
        )
    if preferred:
        raise WhisperRuntimeError(
            f"GPU service plugin '{preferred}' is not installed or active. Install and enable it in Plugin Hub.",
            code="unavailable",
            status_code=503,
        )
    raise WhisperRuntimeError(
        "No managed GPU Whisper service plugin is installed. Install 'Whisper GPU (NVIDIA CUDA)' or "
        "'Whisper GPU (AMD / Intel Vulkan)' in Plugin Hub.",
        code="unavailable",
        status_code=503,
    )


def whisper_availability() -> dict[str, Any]:
    """Return structured availability state for WhisperAI (transcriber or standalone GPU service)."""
    transcriber = whisper_installation()
    transcriber_live = _is_installation_live(transcriber)
    gpu_row = whisper_gpu_service_installation()
    if transcriber is None and gpu_row is None:
        return {
            "installed": False,
            "transcriber_plugin_installed": False,
            "active": False,
            "enabled": False,
            "configured": False,
            "available": False,
            "plugin_id": WHISPER_PLUGIN_ID,
            "version": None,
            "reason": "WhisperAI plugin is not installed. Install it from Plugin Hub.",
        }

    gpu_status = whisper_gpu_services_status()
    live_gpu_row: dict[str, Any] | None = None
    if gpu_status.get("managed_containers_available"):
        for svc in gpu_status.get("gpu_services", ()):
            if svc["installed"] and svc["enabled"] and svc["active"] and svc["ready"]:
                live_gpu_row = whisper_gpu_service_installation(str(svc["id"]))
                if live_gpu_row is not None:
                    break
    if live_gpu_row is None:
        for svc in gpu_status.get("gpu_services", ()):
            if svc["installed"] and svc["enabled"] and svc["active"]:
                live_gpu_row = whisper_gpu_service_installation(str(svc["id"]))
                if live_gpu_row is not None:
                    break

    if transcriber_live:
        installation = transcriber
    elif live_gpu_row is not None:
        installation = live_gpu_row
    else:
        installation = transcriber or gpu_row
    assert installation is not None

    plugin_id = str(installation.get("provider_id") or WHISPER_PLUGIN_ID)
    version = installation.get("active_version") or installation.get("staged_version")
    enabled = bool(installation.get("enabled", True))
    active = bool(
        installation.get("active_version")
        and installation.get("state") == "active"
        and not installation.get("revoked")
        and not installation.get("blocked")
    )
    if not enabled:
        return {
            "installed": True,
            "transcriber_plugin_installed": transcriber is not None,
            "active": active,
            "enabled": False,
            "configured": False,
            "available": False,
            "plugin_id": plugin_id,
            "version": version,
            "reason": "WhisperAI plugin is disabled in Plugin Hub.",
        }
    if not active or plugin_id in _WITHDRAWN_PLUGINS:
        return {
            "installed": True,
            "transcriber_plugin_installed": transcriber is not None,
            "active": False,
            "enabled": True,
            "configured": False,
            "available": False,
            "plugin_id": plugin_id,
            "version": version,
            "reason": "WhisperAI plugin is not active.",
        }
    try:
        config, _ = _effective_config_and_secrets(installation)
    except Exception:
        config = _default_config_for_installation(installation)
    api_mode = str(config.get("api_mode") or "local").strip().lower()
    endpoint = str(config.get("endpoint") or "").strip()
    if api_mode == "managed_gpu":
        if not gpu_status.get("managed_containers_available"):
            reason = (
                str(gpu_status.get("managed_containers_reason") or "").strip()
                or "Managed GPU containers are not available on this host."
            )
            return {
                "installed": True,
                "transcriber_plugin_installed": transcriber is not None,
                "active": True,
                "enabled": True,
                "configured": False,
                "available": False,
                "plugin_id": plugin_id,
                "version": version,
                "reason": reason,
            }
        preferred = str(config.get("gpu_service_id") or "").strip().lower()
        matching_active = [
            svc
            for svc in gpu_status.get("gpu_services", ())
            if (not preferred or svc["id"] == preferred)
            and svc["installed"]
            and svc["enabled"]
            and svc["active"]
        ]
        matching_ready = [svc for svc in matching_active if svc.get("ready")]
        if not matching_ready:
            reason = (
                "Whisper GPU container service plugin is not ready yet."
                if matching_active
                else "Install and enable a Whisper GPU container service plugin in Plugin Hub."
            )
            return {
                "installed": True,
                "transcriber_plugin_installed": transcriber is not None,
                "active": True,
                "enabled": True,
                "configured": False,
                "available": False,
                "plugin_id": plugin_id,
                "version": version,
                "reason": reason,
            }
    elif not transcriber_live:
        reason = (
            "WhisperAI plugin is disabled or inactive in Plugin Hub. Re-enable it or switch Engine Mode to Managed GPU Container."
            if transcriber is not None
            else "Install the WhisperAI plugin in Plugin Hub for local CPU or external modes, or switch Engine Mode to Managed GPU Container."
        )
        return {
            "installed": True,
            "transcriber_plugin_installed": transcriber is not None,
            "active": True,
            "enabled": True,
            "configured": False,
            "available": False,
            "plugin_id": plugin_id,
            "version": version,
            "reason": reason,
        }
    elif api_mode not in {"local", "local_parakeet"} and not endpoint:
        return {
            "installed": True,
            "transcriber_plugin_installed": True,
            "active": True,
            "enabled": True,
            "configured": False,
            "available": False,
            "plugin_id": plugin_id,
            "version": version,
            "reason": "WhisperAI external endpoint is not configured.",
        }
    return {
        "installed": True,
        "transcriber_plugin_installed": transcriber is not None,
        "active": True,
        "enabled": True,
        "configured": True,
        "available": True,
        "plugin_id": plugin_id,
        "version": version,
        "reason": "",
    }


def get_whisper_settings() -> dict[str, Any]:
    """Return redacted WhisperAI settings, fallback switches, and plugin status."""
    from app.config import settings

    availability = whisper_availability()
    installation = _config_owner_installation()
    config = (
        _default_config_for_installation(installation)
        if installation is not None
        else dict(DEFAULT_WHISPER_CONFIG)
    )
    api_key_set = False
    if installation is not None:
        try:
            eff, secrets = _effective_config_and_secrets(installation)
            config.update(eff)
            api_key_set = bool(secrets.get("api_key"))
        except Exception:
            api_key_set = _api_key_configured(installation)

    general = getattr(settings, "general", None)
    gpu_status = whisper_gpu_services_status(include_image_inspect=True)
    return {
        **availability,
        **gpu_status,
        "config": config,
        "api_key_configured": api_key_set,
        "use_whisper_fallback": bool(getattr(general, "use_whisper_fallback", False)),
        "use_whisper_fallback_series": bool(
            getattr(general, "use_whisper_fallback_series", False)
        ),
    }


def _coerce_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return default


def _parse_int_field(value: Any, name: str, *, default: int | None = None) -> int:
    if value in (None, ""):
        if default is not None:
            return default
        raise ValueError(f"{name} must be an integer")
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer") from exc


def _sanitize_config_patch(raw: Mapping[str, Any]) -> dict[str, Any]:
    patch: dict[str, Any] = {}
    if "api_mode" in raw:
        mode = str(raw["api_mode"] or "local").strip().lower()
        if mode not in {
            "local",
            "local_parakeet",
            "managed_gpu",
            "whisper_asr",
            "openai_compatible",
        }:
            raise ValueError(
                "api_mode must be local, local_parakeet, managed_gpu, whisper_asr, or openai_compatible"
            )
        patch["api_mode"] = mode
    if "gpu_service_id" in raw:
        gpu_id = str(raw["gpu_service_id"] or "").strip().lower()
        if gpu_id and gpu_id not in _GPU_SERVICE_CAPABILITY:
            raise ValueError(
                "gpu_service_id must be empty, whisper_gpu_cuda, or whisper_gpu_vulkan"
            )
        patch["gpu_service_id"] = gpu_id
    if "endpoint" in raw:
        endpoint = str(raw["endpoint"] or "").strip()
        if endpoint:
            parsed = urlsplit(endpoint)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("endpoint must be a valid http:// or https:// URL")
        patch["endpoint"] = endpoint
    if "model" in raw:
        patch["model"] = str(raw["model"] or "").strip()
    if "custom_model_path" in raw:
        cpath = str(raw["custom_model_path"] or "").strip()
        if "\x00" in cpath:
            raise ValueError("custom_model_path contains invalid characters")
        patch["custom_model_path"] = cpath
    if "threads" in raw:
        val = _parse_int_field(raw["threads"], "threads", default=0)
        if val < 0 or val > 64:
            raise ValueError("threads must be between 0 and 64")
        patch["threads"] = val
    if "beam_size" in raw:
        val = _parse_int_field(raw["beam_size"], "beam_size", default=5)
        if val < 1 or val > 10:
            raise ValueError("beam_size must be between 1 and 10")
        patch["beam_size"] = val
    if "audio_format" in raw:
        fmt = str(raw["audio_format"] or "flac").strip().lower()
        if fmt not in {"flac", "wav", "mp3", "ogg"}:
            raise ValueError("audio_format must be flac, wav, mp3, or ogg")
        patch["audio_format"] = fmt
    if "vad_filter" in raw:
        patch["vad_filter"] = _coerce_bool(raw["vad_filter"])
    if "word_timestamps" in raw:
        patch["word_timestamps"] = _coerce_bool(raw["word_timestamps"])
    if "temperature" in raw:
        val = raw["temperature"]
        if val in (None, ""):
            patch["temperature"] = 0.0
        else:
            if isinstance(val, bool):
                raise ValueError("temperature must be a number between 0.0 and 1.0")
            try:
                temp = float(val)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    "temperature must be a number between 0.0 and 1.0"
                ) from exc
            if not math.isfinite(temp) or temp < 0.0 or temp > 1.0:
                raise ValueError("temperature must be between 0.0 and 1.0")
            patch["temperature"] = temp
    if "initial_prompt" in raw:
        patch["initial_prompt"] = str(raw["initial_prompt"] or "").strip()
    if "ffmpeg_path" in raw:
        ff_raw = str(raw["ffmpeg_path"] or "ffmpeg").strip() or "ffmpeg"
        if "\x00" in ff_raw:
            raise ValueError("ffmpeg_path contains invalid characters")
        if ff_raw.lower() not in {"ffmpeg", "ffmpeg.exe"}:
            ff_path = Path(ff_raw)
            if not ff_path.is_absolute() or ff_path.name.lower() not in {
                "ffmpeg",
                "ffmpeg.exe",
            }:
                raise ValueError(
                    "ffmpeg_path must be 'ffmpeg' or an absolute path to an ffmpeg executable"
                )
        patch["ffmpeg_path"] = ff_raw
    if "response_timeout_seconds" in raw:
        val = _parse_int_field(
            raw["response_timeout_seconds"], "response_timeout_seconds"
        )
        if val < 1 or val > 3600:
            raise ValueError("response_timeout_seconds must be between 1 and 3600")
        patch["response_timeout_seconds"] = val
    if "transcription_timeout_seconds" in raw:
        val = _parse_int_field(
            raw["transcription_timeout_seconds"], "transcription_timeout_seconds"
        )
        if val < 1 or val > 86400:
            raise ValueError(
                "transcription_timeout_seconds must be between 1 and 86400"
            )
        patch["transcription_timeout_seconds"] = val
    if "pass_video_name" in raw:
        patch["pass_video_name"] = _coerce_bool(raw["pass_video_name"])
    if raw.get("clear_api_key") is True:
        patch["api_key"] = ""
    elif "api_key" in raw and raw["api_key"] is not None:
        api_key = str(raw["api_key"]).strip()
        if api_key:
            patch["api_key"] = api_key
    return patch


def save_whisper_settings(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Persist WhisperAI settings to the canonical Bazarr-owned store and global fallback switches."""
    from app.config import settings, write_config

    installation = _config_owner_installation()
    if installation is None:
        raise WhisperRuntimeError(
            "WhisperAI plugin is not installed.", code="unavailable", status_code=404
        )

    raw_config = payload.get("config")
    config_input: Mapping[str, Any] = (
        raw_config if isinstance(raw_config, Mapping) else payload
    )
    patch = _sanitize_config_patch(config_input)
    if payload.get("clear_api_key") is True:
        patch["api_key"] = ""
    elif "api_key" in payload and payload["api_key"] is not None:
        key_val = str(payload["api_key"]).strip()
        if key_val:
            patch["api_key"] = key_val

    if patch:
        with _SETTINGS_LOCK:
            stored = dict(_load_canonical_settings())
            for key, value in patch.items():
                if key == "api_key":
                    if value == "":
                        stored.pop("api_key", None)
                    else:
                        stored["api_key"] = _encrypt_api_key(str(value))
                else:
                    stored[key] = value
            _write_canonical_settings(stored)

    fallback_changed = False
    if "use_whisper_fallback" in payload:
        settings.general.use_whisper_fallback = _coerce_bool(
            payload["use_whisper_fallback"]
        )
        fallback_changed = True
    if "use_whisper_fallback_series" in payload:
        settings.general.use_whisper_fallback_series = _coerce_bool(
            payload["use_whisper_fallback_series"]
        )
        fallback_changed = True
    if fallback_changed:
        write_config()

    return get_whisper_settings()


def migrate_legacy_whisper_settings(plugin_id: str = WHISPER_PLUGIN_ID) -> bool:
    """Idempotently migrate legacy Subtitle Hub or config.yaml WhisperAI settings."""
    from app.config import settings, write_config
    from provider_hub import state as hub_state

    raw_state = hub_state.load_state()
    installations = raw_state.get("installations") or {}
    target = installations.get(plugin_id)
    if not isinstance(target, dict) or kind_of(target) != TRANSCRIBER:
        return False

    existing_cfg = _load_canonical_settings(installations=installations)
    if existing_cfg.get("api_mode") or str(existing_cfg.get("endpoint") or "").strip():
        return False

    migrated: dict[str, Any] = {}
    legacy_row = installations.get(LEGACY_WHISPER_PROVIDER_ID)
    legacy_cfg = legacy_row.get("config") if isinstance(legacy_row, dict) else None
    if isinstance(legacy_cfg, dict):
        lcfg = legacy_cfg
        if str(lcfg.get("endpoint") or "").strip():
            migrated["endpoint"] = str(lcfg["endpoint"]).strip()
        if str(lcfg.get("ffmpeg_path") or "").strip():
            migrated["ffmpeg_path"] = str(lcfg["ffmpeg_path"]).strip()
        if lcfg.get("response_timeout_seconds"):
            migrated["response_timeout_seconds"] = int(lcfg["response_timeout_seconds"])
        if lcfg.get("transcription_timeout_seconds"):
            migrated["transcription_timeout_seconds"] = int(
                lcfg["transcription_timeout_seconds"]
            )
        if "pass_video_name" in lcfg:
            migrated["pass_video_name"] = _coerce_bool(lcfg["pass_video_name"])

    enabled = list(getattr(settings.general, "enabled_providers", None) or [])
    if not migrated.get("endpoint"):
        legacy_section = getattr(settings, "whisperai", None)
        if legacy_section is not None:
            endpoint = str(getattr(legacy_section, "endpoint", "") or "").strip()
            # Only migrate config.yaml whisperai settings when the user actually
            # enabled whisperai or customized the endpoint away from the built-in default.
            customized = bool(
                endpoint and endpoint.rstrip("/") != _LEGACY_DEFAULT_ENDPOINT
            )
            if endpoint and (LEGACY_WHISPER_PROVIDER_ID in enabled or customized):
                migrated["endpoint"] = endpoint
                resp = getattr(legacy_section, "response", None)
                if resp:
                    migrated["response_timeout_seconds"] = max(1, min(int(resp), 3600))
                timeout = getattr(legacy_section, "timeout", None)
                if timeout:
                    migrated["transcription_timeout_seconds"] = max(
                        1, min(int(timeout), 86400)
                    )
                migrated["pass_video_name"] = _coerce_bool(
                    getattr(legacy_section, "pass_video_name", False)
                )

    if not migrated.get("endpoint"):
        return False

    migrated.setdefault("api_mode", "whisper_asr")
    sanitized = _sanitize_config_patch(migrated)
    with _SETTINGS_LOCK:
        stored = dict(existing_cfg)
        stored.update(sanitized)
        _write_canonical_settings(stored)

    # Remove whisperai from Subtitle Hub waterfall enabled_providers so it does not run twice.
    if LEGACY_WHISPER_PROVIDER_ID in enabled:
        settings.general.enabled_providers = [
            p for p in enabled if p != LEGACY_WHISPER_PROVIDER_ID
        ]
        try:
            write_config()
        except Exception:
            logger.debug(
                "Could not persist enabled_providers cleanup during whisper migration"
            )

    logger.info(
        "Migrated legacy WhisperAI settings into canonical store for plugin %s",
        plugin_id,
    )
    return True


def _plugin_op_lock(plugin_id: str) -> threading.Lock:
    with _PLUGIN_OP_LOCKS_GUARD:
        lock = _PLUGIN_OP_LOCKS.get(plugin_id)
        if lock is None:
            lock = threading.Lock()
            _PLUGIN_OP_LOCKS[plugin_id] = lock
        return lock


def _resolve_transcriber(plugin_id: str) -> ResolvedTranscriber | None:
    from provider_hub.seed import resolve_paths
    from provider_hub.state import provider_hub_dir

    if not isinstance(plugin_id, str) or not _PLUGIN_ID_RE.match(plugin_id):
        return None
    installation = whisper_installation(plugin_id)
    if installation is None or not _is_installation_live(installation):
        return None
    bundle = installation.get("active_path")
    python = installation.get("python_path")
    manifest = installation.get("manifest")
    if not bundle or not python or not isinstance(manifest, dict):
        return None
    module, name = manifest.get("entry_module"), manifest.get("entry_class")
    if (
        not isinstance(module, str)
        or not isinstance(name, str)
        or not _ENTRY_PART_RE.match(module)
        or not _CLASS_NAME_RE.match(name)
    ):
        return None
    paths = resolve_paths(provider_hub_dir(), manifest, bundle, python)
    if paths is None:
        return None
    bundle_path, python_path = paths
    data_key = installation.get("active_data_key")
    return ResolvedTranscriber(
        plugin_id=plugin_id,
        interpreter=python_path,
        bundle=bundle_path,
        entry=f"{module}:{name}",
        manifest=manifest,
        data_key=data_key if isinstance(data_key, str) and data_key else None,
    )


def _reserved_ports() -> set[int]:
    try:
        from provider_hub.provider_roots import own_ports

        return set(own_ports())
    except Exception:
        return set()


def _allowed_custom_model_roots(data_dir: Path, config_dir: Path) -> tuple[Path, ...]:
    roots = [
        data_dir,
        config_dir / "whisper_models",
        config_dir / "models",
    ]
    models_mount = Path("/models")
    if models_mount.is_dir():
        roots.append(models_mount)
    return tuple(roots)


def _validate_custom_model_path(raw_path: str, allowed_roots: Iterable[Path]) -> Path:
    """Validate that custom_model_path is a non-symlink regular .bin/.gguf file in an allowed directory."""
    cleaned = str(raw_path or "").strip()
    if not cleaned or "\x00" in cleaned:
        raise WhisperRuntimeError(
            "custom_model_path is invalid.",
            code="invalid_config",
            status_code=400,
        )
    path = Path(cleaned)
    if not path.is_absolute():
        raise WhisperRuntimeError(
            "custom_model_path must be an absolute file path.",
            code="invalid_config",
            status_code=400,
        )
    if path.suffix.lower() not in {".bin", ".gguf"}:
        raise WhisperRuntimeError(
            "custom_model_path must point to a .bin or .gguf model file.",
            code="invalid_config",
            status_code=400,
        )
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise WhisperRuntimeError(
            f"custom_model_path does not exist: {cleaned}",
            code="invalid_config",
            status_code=400,
        ) from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise WhisperRuntimeError(
            "custom_model_path must be a regular non-symlink file.",
            code="invalid_config",
            status_code=400,
        )
    real_target = os.path.realpath(path)
    if os.path.normpath(os.fspath(path)) != real_target:
        # Reject paths traversing symlinks to reach outside allowed directories.
        raise WhisperRuntimeError(
            "custom_model_path must not traverse symlinks.",
            code="invalid_config",
            status_code=400,
        )
    allowed_real = [os.path.realpath(r) for r in allowed_roots]
    if not any(
        real_target.startswith(root.rstrip("/") + "/")
        for root in allowed_real
        if root and root != "/"
    ):
        raise WhisperRuntimeError(
            "custom_model_path must reside inside the Whisper plugin data or models directory.",
            code="invalid_config",
            status_code=400,
        )
    return Path(real_target)


def _secret_files_for_policy(config_dir: Path) -> list[Path]:
    try:
        from provider_hub.worker import _secret_files

        return list(_secret_files(config_dir))
    except Exception:
        return []


def _worker_spec(
    resolved: ResolvedTranscriber,
    data: Path,
    temp: Path,
    ports: frozenset[int],
    *,
    include_media: bool = False,
    video_path: str | os.PathLike[str] | None = None,
    extra_read_files: Iterable[str | os.PathLike[str]] = (),
):
    from app.get_args import args
    from provider_hub.provider_roots import (
        backup_folders,
        binary_folders,
        program_folders,
    )
    from provider_hub.runtime.environment import worker_environment
    from provider_hub.sandbox import capabilities
    from provider_hub.sandbox.policy import (
        PROVIDER_EXTRA_READ_PATHS,
        PROVIDER_LIMITS,
        RuntimeSpec,
        SandboxPolicy,
        provider_tree_grants,
    )

    del include_media  # Media access is scoped to single video_path via read_files.

    for folder in (data, temp):
        if folder.is_symlink():
            raise WhisperRuntimeError(
                f"Refusing to use symlinked plugin directory: {folder}",
                code="internal",
                status_code=500,
            )
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        if folder.is_symlink():
            raise WhisperRuntimeError(
                f"Refusing to use symlinked plugin directory: {folder}",
                code="internal",
                status_code=500,
            )
        if os.name != "nt":
            try:
                os.chmod(folder, 0o700)
            except OSError:
                pass

    sdk_root = _sdk_root()
    config_dir = Path(args.config_dir)
    backups = backup_folders()
    shields = [config_dir, *backups]
    managed_binaries = config_dir / "managed" / "bin"

    extra_ro: list[Any] = [
        resolved.bundle,
        sdk_root,
        *PROVIDER_EXTRA_READ_PATHS,
        managed_binaries,
    ]
    extra_ro.extend(
        provider_tree_grants([*program_folders(), *binary_folders()], shields)
    )

    read_files: list[str | os.PathLike[str]] = []
    if video_path is not None and str(video_path).strip():
        vpath = Path(os.fspath(video_path))
        if vpath.is_file():
            read_files.append(vpath)
    read_files.extend(item for item in extra_read_files if str(item).strip())

    protected: list[Path] = [
        config_dir / "config",
        config_dir / "db",
        config_dir / _WHISPER_SETTINGS_FILENAME,
        *_secret_files_for_policy(config_dir),
        *backups,
    ]

    policy = SandboxPolicy.for_interpreter(
        resolved.interpreter,
        read_only=extra_ro,
        read_write=[data, temp],
        read_files=read_files,
        connect_ports=ports,
        reserved_ports=_reserved_ports(),
        protected_paths=protected,
    )
    env = worker_environment(
        TRANSCRIBER,
        home=data,
        tmpdir=temp,
        path_prepend=[resolved.interpreter.parent],
        extra={
            "BAZARR_PLUGIN_DATA_DIR": os.fspath(data),
            "BAZARR_PLUGIN_TEMP_DIR": os.fspath(temp),
        },
    )
    interp_bin = os.fspath(resolved.interpreter.parent)
    host_path = os.environ.get("PATH") or ""
    base_parts = (
        host_path.split(os.pathsep)
        if host_path
        else env.get("PATH", "").split(os.pathsep)
    )
    merged_parts = [p for p in [interp_bin, *base_parts] if p]
    env["PATH"] = os.pathsep.join(dict.fromkeys(merged_parts))
    return RuntimeSpec(
        interpreter=os.fspath(resolved.interpreter),
        args=(
            "-I",
            "-B",
            os.fspath(sdk_root / "bazarr_plugin_sdk" / "_bootstrap.py"),
            "--entry",
            resolved.entry,
            "--path",
            os.fspath(resolved.bundle),
        ),
        cwd=os.fspath(resolved.bundle),
        env=env,
        policy=policy,
        limits=PROVIDER_LIMITS,
        seccomp=False,
        block_mptcp=True,
        require_capabilities=capabilities.supported(),
    )


def _unpack_result(result) -> Any:
    raw = result.result
    if isinstance(raw, dict) and raw.get(IN_DATA_KEY) is True:
        raw = json.loads((result.data or b"").decode("utf-8"))
    if isinstance(raw, dict) and WRAPPED_KEY in raw:
        return raw[WRAPPED_KEY]
    return raw


def _translate_worker_error(exc: Exception) -> WhisperRuntimeError:
    from provider_hub.runtime.errors import (
        RequestCancelled,
        RequestFailed,
        RequestTimeout,
    )

    if isinstance(exc, WhisperRuntimeError):
        return exc
    if isinstance(exc, RequestCancelled):
        return WhisperRuntimeError(
            str(exc) or "WhisperAI request cancelled.",
            code="cancelled",
            status_code=499,
        )
    if isinstance(exc, RequestTimeout):
        return WhisperRuntimeError(
            str(exc) or "WhisperAI request timed out.",
            code="dependency_unavailable",
            status_code=504,
        )
    if isinstance(exc, RequestFailed):
        code = str(getattr(exc, "code", "") or "internal")
        message = str(exc) or "WhisperAI worker error"
        status_map = {
            "invalid_config": 400,
            "auth_required": 401,
            "dependency_unavailable": 503,
            "cancelled": 499,
        }
        return WhisperRuntimeError(
            message,
            code=code,
            status_code=status_map.get(code, 502),
        )
    return WhisperRuntimeError(str(exc) or "WhisperAI worker error", code="internal")


def _ports_for_transcriber_op(
    op: str, cfg: Mapping[str, Any] | None, endpoint_hint: str | None
) -> frozenset[int]:
    """Compute minimal outbound TCP ports for a transcriber worker call."""
    if op == "delete_model":
        return frozenset()
    api_mode = str((cfg or {}).get("api_mode") or "local").strip().lower()
    if op == "download_model":
        origins = [endpoint_hint] if endpoint_hint else []
        return frozenset((DEFAULT_PORTS | _ports_of(origins)) - _reserved_ports())
    if api_mode in {"local", "local_parakeet"}:
        return frozenset()
    origins: list[str] = []
    if endpoint_hint:
        origins.append(endpoint_hint)
    if isinstance(cfg, Mapping) and cfg.get("endpoint"):
        origins.append(str(cfg["endpoint"]))
    return frozenset(_ports_of(origins) - _reserved_ports())


def call_transcriber(
    op: str,
    params: dict[str, Any],
    *,
    secrets: Mapping[str, str] | None = None,
    endpoint_hint: str | None = None,
    timeout: float = 60.0,
    include_media: bool = False,
    video_path: str | os.PathLike[str] | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    plugin_id: str | None = None,
) -> Any:
    """Execute one operation against the active WhisperAI transcriber worker."""
    from app.get_args import args
    from provider_hub.runtime.pool import launcher_spawn
    from provider_hub.runtime.session import SessionLimits, WorkerSession
    from provider_hub.state import provider_hub_dir

    installation = whisper_installation(plugin_id or WHISPER_PLUGIN_ID)
    if installation is None:
        raise WhisperRuntimeError(
            "WhisperAI plugin is not installed.", code="unavailable", status_code=503
        )
    pid = str(installation.get("provider_id") or WHISPER_PLUGIN_ID)
    if not installation.get("enabled", True):
        raise WhisperRuntimeError(
            "WhisperAI plugin is disabled in Plugin Hub.",
            code="unavailable",
            status_code=503,
        )
    if (
        installation.get("state") != "active"
        or not installation.get("active_version")
        or installation.get("revoked")
        or installation.get("blocked")
        or pid in _WITHDRAWN_PLUGINS
    ):
        raise WhisperRuntimeError(
            "WhisperAI plugin is not active.",
            code="unavailable",
            status_code=503,
        )
    resolved = _resolve_transcriber(pid)
    if resolved is None:
        raise WhisperRuntimeError(
            "WhisperAI plugin has no active release.",
            code="unavailable",
            status_code=503,
        )

    plugin_run_dir = provider_hub_dir() / "run" / pid
    data_dir = plugin_run_dir / "data"
    config_dir = Path(args.config_dir)

    cfg = params.get("config") or (params.get("request") or {}).get("config")
    extra_read_files: list[Path] = []
    if isinstance(cfg, Mapping):
        custom_path = str(cfg.get("custom_model_path") or "").strip()
        if custom_path:
            validated_model = _validate_custom_model_path(
                custom_path, _allowed_custom_model_roots(data_dir, config_dir)
            )
            extra_read_files.append(validated_model)

    if video_path is None and op == "transcribe":
        req_obj = params.get("request")
        if isinstance(req_obj, Mapping) and req_obj.get("video_path"):
            video_path = str(req_obj["video_path"])

    ports = _ports_for_transcriber_op(
        op, cfg if isinstance(cfg, Mapping) else None, endpoint_hint
    )

    op_lock = _plugin_op_lock(pid) if op in _HEAVY_TRANSCRIBER_OPS else None
    lock_acquired = False
    if op_lock is not None:
        while not lock_acquired:
            if cancel_check and cancel_check():
                raise WhisperRuntimeError(
                    "WhisperAI transcription cancelled.",
                    code="cancelled",
                    status_code=499,
                )
            lock_acquired = op_lock.acquire(timeout=0.25)

    call_dir = plugin_run_dir / "call" / uuid.uuid4().hex[:12]
    temp_dir = call_dir / "tmp"
    session = None
    session_key = f"{pid}:{call_dir.name}"
    try:
        spawn = launcher_spawn(
            lambda: _worker_spec(
                resolved,
                data_dir,
                temp_dir,
                ports,
                include_media=include_media,
                video_path=video_path,
                extra_read_files=extra_read_files,
            ),
            require_sandbox=False,
        )
        limits = SessionLimits(handshake_timeout=min(30.0, max(5.0, float(timeout))))
        session = WorkerSession(spawn=spawn, kind=TRANSCRIBER, limits=limits, name=pid)
        with _POOL_LOCK:
            _ACTIVE_SESSIONS[session_key] = session
        session.start()
        handle = session.submit(
            op,
            params,
            timeout=float(timeout),
            secrets=dict(secrets or {}) or None,
            on_progress=on_progress,
        )
        if cancel_check is not None:
            while True:
                if cancel_check():
                    handle.cancel("cancelled")
                    raise WhisperRuntimeError(
                        "WhisperAI transcription cancelled.",
                        code="cancelled",
                        status_code=499,
                    )
                try:
                    result = handle.wait(timeout=0.5)
                    break
                except TimeoutError:
                    continue
        else:
            result = handle.wait(timeout=float(timeout) + 5.0)
        return _unpack_result(result)
    except Exception as exc:
        raise _translate_worker_error(exc) from exc
    finally:
        with _POOL_LOCK:
            _ACTIVE_SESSIONS.pop(session_key, None)
        if session is not None:
            try:
                session.close()
            except Exception:
                logger.debug("Ignoring WhisperAI worker close error", exc_info=True)
        shutil.rmtree(call_dir, ignore_errors=True)
        if lock_acquired and op_lock is not None:
            op_lock.release()


def _merge_draft_config_and_secrets(
    draft: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, str]]:
    installation = _config_owner_installation()
    base_config = (
        _default_config_for_installation(installation)
        if installation is not None
        else dict(DEFAULT_WHISPER_CONFIG)
    )
    base_secrets: dict[str, str] = {}
    if installation is not None:
        try:
            base_config, base_secrets = _effective_config_and_secrets(installation)
        except Exception:
            pass

    draft_map: Mapping[str, Any] = draft or {}
    raw_cfg = draft_map.get("config")
    config_src: Mapping[str, Any] = (
        raw_cfg if isinstance(raw_cfg, Mapping) else draft_map
    )
    sanitized = _sanitize_config_patch(config_src)
    merged = dict(base_config)
    for key in NON_SECRET_CONFIG_KEYS:
        if key in sanitized:
            merged[key] = sanitized[key]

    secrets = dict(base_secrets)
    explicit_key = False
    if (
        draft_map.get("clear_api_key") is True
        or config_src.get("clear_api_key") is True
    ):
        secrets.pop("api_key", None)
    else:
        raw_key = draft_map.get("api_key", config_src.get("api_key"))
        if isinstance(raw_key, str) and raw_key.strip():
            secrets["api_key"] = raw_key.strip()
            explicit_key = True

    if not explicit_key and "endpoint" in sanitized:
        saved_origin = _origin_of(str(base_config.get("endpoint") or ""))
        draft_origin = _origin_of(str(merged.get("endpoint") or ""))
        if saved_origin != draft_origin:
            secrets.pop("api_key", None)

    return merged, secrets


def _direct_probe_ffmpeg(ffmpeg_path: str) -> str | None:
    try:
        ffmpeg_exe = _resolve_safe_ffmpeg(ffmpeg_path)
    except WhisperRuntimeError as exc:
        if exc.code == "unavailable":
            return None
        raise
    try:
        proc = subprocess.run(
            [ffmpeg_exe, "-version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    first = (proc.stdout or proc.stderr or "").splitlines()
    return first[0].strip() if first else "ffmpeg"


class _TrackingHTTPHandler(urllib.request.HTTPHandler):
    def __init__(
        self, on_connection: Callable[[http.client.HTTPConnection], None]
    ) -> None:
        super().__init__()
        self._on_connection = on_connection

    def http_open(self, req: urllib.request.Request) -> Any:
        def _factory(host: str, **kwargs: Any) -> http.client.HTTPConnection:
            conn = http.client.HTTPConnection(host, **kwargs)
            self._on_connection(conn)
            return conn

        return self.do_open(_factory, req)


class _TrackingHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(
        self, on_connection: Callable[[http.client.HTTPConnection], None]
    ) -> None:
        super().__init__()
        self._on_connection = on_connection

    def https_open(self, req: urllib.request.Request) -> Any:
        def _factory(host: str, **kwargs: Any) -> http.client.HTTPSConnection:
            conn = http.client.HTTPSConnection(host, **kwargs)
            self._on_connection(conn)
            return conn

        return self.do_open(_factory, req)


def _cancellable_http_opener(
    on_connection: Callable[[http.client.HTTPConnection], None],
) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _TrackingHTTPHandler(on_connection),
        _TrackingHTTPSHandler(on_connection),
    )


def _response_socket(resp: Any) -> Any:
    fp = getattr(resp, "fp", None)
    raw = getattr(fp, "raw", None)
    return getattr(raw, "_sock", None)


def _abort_http_holder(conn_lock: threading.Lock, holder: dict[str, Any]) -> None:
    with conn_lock:
        conn = holder.get("conn")
        resp = holder.get("resp")
        resp_sock = holder.get("resp_sock")
    sockets: list[Any] = []
    if conn is not None:
        conn_sock = getattr(conn, "sock", None)
        if conn_sock is not None:
            sockets.append(conn_sock)
        conn_resp = getattr(conn, "_HTTPConnection__response", None)
        if resp is None and conn_resp is not None:
            resp = conn_resp
    if resp_sock is None and resp is not None:
        resp_sock = _response_socket(resp)
    if resp_sock is not None:
        sockets.append(resp_sock)
    # Shut down every underlying socket before closing conn or resp:
    # HTTPConnection.close() calls response.close(), which otherwise blocks on
    # BufferedReader's lock until the socket timeout expires.
    for sock in sockets:
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)
    if conn is not None:
        with contextlib.suppress(OSError, http.client.HTTPException):
            conn.close()
    if resp is not None:
        with contextlib.suppress(OSError, http.client.HTTPException):
            resp.close()


def _open_cancellable_request(
    req: urllib.request.Request,
    *,
    req_timeout: float,
    service_id: str,
    cancel_check: Callable[[], bool],
    remaining_seconds: Callable[[], float],
) -> bytes:
    """Execute a blocking HTTP POST on a worker thread and tear down its socket on cancel."""
    done = threading.Event()
    abort_requested = threading.Event()
    conn_lock = threading.Lock()
    holder: dict[str, Any] = {
        "conn": None,
        "resp": None,
        "resp_sock": None,
        "data": None,
        "exc": None,
    }

    def _abort() -> None:
        abort_requested.set()
        _abort_http_holder(conn_lock, holder)

    def _register_conn(conn: http.client.HTTPConnection) -> None:
        with conn_lock:
            holder["conn"] = conn
        if abort_requested.is_set():
            _abort()

    def _do_request() -> None:
        try:
            opener = (
                _cancellable_http_opener(_register_conn)
                if _direct_http_opener is _DEFAULT_DIRECT_HTTP_OPENER
                else _direct_http_opener()
            )
            resp = opener.open(req, timeout=req_timeout)
            with conn_lock:
                holder["resp"] = resp
                holder["resp_sock"] = _response_socket(resp)
            if abort_requested.is_set():
                _abort()
            try:
                holder["data"] = _read_bounded_response(resp, _MAX_RESPONSE_BYTES)
            finally:
                resp.close()
        except Exception as exc:
            holder["exc"] = exc
        finally:
            done.set()

    worker = threading.Thread(
        target=_do_request,
        name=f"whisper-gpu-http-{service_id or 'default'}",
        daemon=True,
    )
    worker.start()
    while not done.wait(0.25):
        if cancel_check():
            _abort()
            worker.join(0.5)
            if worker.is_alive():
                _abort()
                worker.join(1.5)
            raise WhisperRuntimeError(
                "WhisperAI transcription cancelled.",
                code="cancelled",
                status_code=499,
            )
        try:
            remaining_seconds()
        except Exception:
            _abort()
            worker.join(1.0)
            raise
    if cancel_check():
        raise WhisperRuntimeError(
            "WhisperAI transcription cancelled.",
            code="cancelled",
            status_code=499,
        )
    if holder["exc"] is not None:
        raise holder["exc"]
    return bytes(holder["data"] or b"")


def _direct_http_opener() -> urllib.request.OpenerDirector:
    # Bypass any ambient HTTP proxy when talking to Bazarr+'s private authenticating front.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


_DEFAULT_DIRECT_HTTP_OPENER = _direct_http_opener


def _read_bounded_response(resp: Any, max_bytes: int = _MAX_RESPONSE_BYTES) -> bytes:
    try:
        data = resp.read(max_bytes + 1)
    except TypeError:
        data = resp.read()
    if len(data) > max_bytes:
        raise WhisperRuntimeError(
            f"GPU container response exceeded {max_bytes // (1024 * 1024)} MiB limit.",
            code="internal",
            status_code=502,
        )
    return data


class _StreamingMultipartBody:
    """Re-iterable multipart/form-data body streaming file payloads from disk in 64 KiB chunks."""

    def __init__(
        self,
        fields: Mapping[str, str],
        *,
        file_field: str,
        filename: str,
        mime_type: str,
        file_source: Path | bytes,
        cancel_check: Callable[[], bool] | None = None,
    ) -> None:
        boundary = "----BazarrWhisperGpu" + uuid.uuid4().hex
        prefix_parts: list[bytes] = []
        for key, val in fields.items():
            prefix_parts.append(f"--{boundary}\r\n".encode("ascii"))
            prefix_parts.append(
                f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8")
            )
            prefix_parts.append(str(val).encode("utf-8"))
            prefix_parts.append(b"\r\n")
        prefix_parts.append(f"--{boundary}\r\n".encode("ascii"))
        prefix_parts.append(
            (
                f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
                f"Content-Type: {mime_type}\r\n\r\n"
            ).encode("utf-8")
        )
        self._prefix = b"".join(prefix_parts)
        self._suffix = f"\r\n--{boundary}--\r\n".encode("ascii")
        self._source = file_source
        self._cancel_check = cancel_check
        if isinstance(file_source, Path):
            self._file_size = file_source.stat().st_size
        else:
            self._file_size = len(file_source)
        self.content_type = f"multipart/form-data; boundary={boundary}"
        self.content_length = len(self._prefix) + self._file_size + len(self._suffix)

    def __len__(self) -> int:
        return self.content_length

    def _raise_if_cancelled(self) -> None:
        if self._cancel_check is not None and self._cancel_check():
            raise WhisperRuntimeError(
                "WhisperAI transcription cancelled.",
                code="cancelled",
                status_code=499,
            )

    def __iter__(self) -> Iterator[bytes]:
        self._raise_if_cancelled()
        yield self._prefix
        if isinstance(self._source, Path):
            with open(self._source, "rb") as fh:
                while True:
                    self._raise_if_cancelled()
                    chunk = fh.read(_STREAM_CHUNK_BYTES)
                    if not chunk:
                        break
                    yield chunk
        else:
            view = memoryview(self._source)
            for offset in range(0, len(view), _STREAM_CHUNK_BYTES):
                self._raise_if_cancelled()
                yield bytes(view[offset : offset + _STREAM_CHUNK_BYTES])
        self._raise_if_cancelled()
        yield self._suffix

    def to_bytes(self) -> bytes:
        return b"".join(self)


def _direct_multipart_body(
    fields: Mapping[str, str], files: Mapping[str, tuple[str, bytes, str]]
) -> tuple[bytes, str]:
    boundary = "----BazarrWhisperGpu" + uuid.uuid4().hex
    parts: list[bytes] = []
    for key, val in fields.items():
        parts.append(f"--{boundary}\r\n".encode("ascii"))
        parts.append(
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8")
        )
        parts.append(str(val).encode("utf-8"))
        parts.append(b"\r\n")
    for key, (filename, payload, mime) in files.items():
        parts.append(f"--{boundary}\r\n".encode("ascii"))
        parts.append(
            (
                f'Content-Disposition: form-data; name="{key}"; filename="{filename}"\r\n'
                f"Content-Type: {mime}\r\n\r\n"
            ).encode("utf-8")
        )
        parts.append(payload)
        parts.append(b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _direct_gpu_fetch_models(lease_url: str, timeout: int) -> list[dict[str, str]]:
    url = f"{lease_url.rstrip('/')}/models"
    req = urllib.request.Request(url, method="GET")
    try:
        with _direct_http_opener().open(req, timeout=timeout) as resp:
            raw = _read_bounded_response(resp, _MAX_RESPONSE_BYTES)
    except WhisperRuntimeError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise WhisperRuntimeError(
            f"Could not reach managed GPU container: {exc}",
            code="unavailable",
            status_code=503,
        ) from exc
    try:
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return []
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []
    names: list[str] = []
    for entry in items:
        if isinstance(entry, Mapping) and isinstance(entry.get("id"), str):
            mid = entry["id"].strip()
            if mid and mid not in names:
                names.append(mid)
    names.sort(
        key=lambda m: (
            0 if any(k in m.lower() for k in ("whisper", "parakeet", "asr")) else 1,
            m.lower(),
        )
    )
    return [{"value": m, "label": m} for m in names]


def _direct_select_audio_stream(
    video_path: str,
    ffmpeg_exe: str,
    *,
    preferred_languages: Sequence[str] = (),
) -> int | None:
    """Probe audio tracks with ffprobe and pick the stream matching preferred language."""
    ffprobe_exe = _resolve_safe_ffprobe(ffmpeg_exe)
    if not ffprobe_exe:
        return None
    try:
        proc = subprocess.run(
            [
                ffprobe_exe,
                "-v",
                "error",
                "-select_streams",
                "a",
                "-show_entries",
                "stream=index:stream_tags=language:stream_disposition=default",
                "-of",
                "json",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return None
    streams = payload.get("streams") if isinstance(payload, Mapping) else None
    if not isinstance(streams, list) or not streams:
        return None

    wanted_rank: dict[str, int] = {}
    for item in preferred_languages:
        norm = _normalize_whisper_language(str(item or ""))
        if norm and norm not in wanted_rank:
            wanted_rank[norm] = len(wanted_rank)
    if wanted_rank:
        matches: list[tuple[int, int, int, int]] = []
        for pos, stream in enumerate(streams):
            if not isinstance(stream, Mapping):
                continue
            idx = stream.get("index")
            if not isinstance(idx, int):
                continue
            tags = stream.get("tags")
            lang_tag = (
                str(tags.get("language") or "") if isinstance(tags, Mapping) else ""
            )
            norm = _normalize_whisper_language(lang_tag)
            if norm in wanted_rank:
                disp = stream.get("disposition")
                is_default = (
                    int(disp.get("default") or 0) if isinstance(disp, Mapping) else 0
                )
                matches.append((wanted_rank[norm], 0 if is_default else 1, pos, idx))
        if matches:
            matches.sort(key=lambda item: (item[0], item[1], item[2]))
            return matches[0][3]

    for stream in streams:
        if not isinstance(stream, Mapping):
            continue
        disp = stream.get("disposition")
        if isinstance(disp, Mapping) and int(disp.get("default") or 0) == 1:
            idx = stream.get("index")
            if isinstance(idx, int):
                return idx

    first_idx = streams[0].get("index") if isinstance(streams[0], Mapping) else None
    return first_idx if isinstance(first_idx, int) else None


def _run_ffmpeg_extract_file(
    ffmpeg_exe: str,
    video_path: str,
    out_path: Path,
    stderr_path: Path,
    *,
    fmt_args: list[str],
    stream_index: int | None,
    deadline: float,
    cancel_check: Callable[[], bool] | None,
) -> None:
    cmd = [
        ffmpeg_exe,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(video_path),
    ]
    if stream_index is not None:
        cmd.extend(["-map", f"0:{stream_index}"])
    else:
        cmd.extend(["-map", "0:a:0?"])
    cmd.extend(
        [
            "-vn",
            "-sn",
            "-dn",
            "-ac",
            "1",
            "-ar",
            "16000",
            *fmt_args,
            os.fspath(out_path),
        ]
    )
    try:
        err_fh = open(stderr_path, "wb")
    except OSError as exc:
        raise WhisperRuntimeError(
            f"Could not create ffmpeg stderr log: {exc}",
            code="internal",
            status_code=500,
        ) from exc
    proc = None
    try:
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=err_fh,
            )
        except OSError as exc:
            raise WhisperRuntimeError(
                f"Could not execute ffmpeg at {ffmpeg_exe!r}: {exc}",
                code="unavailable",
                status_code=503,
            ) from exc
        while True:
            rc = proc.poll()
            if rc is not None:
                break
            if cancel_check and cancel_check():
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3.0)
                raise WhisperRuntimeError(
                    "WhisperAI transcription cancelled.",
                    code="cancelled",
                    status_code=499,
                )
            if time.monotonic() > deadline:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3.0)
                raise WhisperRuntimeError(
                    "Audio extraction timed out.",
                    code="timeout",
                    status_code=504,
                )
            time.sleep(0.1)
    finally:
        err_fh.close()
        if proc is not None and proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                pass

    assert proc is not None
    if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
        try:
            stderr = (
                stderr_path.read_bytes()[:300].decode("utf-8", errors="replace").strip()
            )
        except OSError:
            stderr = ""
        raise WhisperRuntimeError(
            f"ffmpeg audio extraction failed: {stderr or 'no audio output'}",
            code="internal",
            status_code=502,
        )


def _direct_extract_audio(
    video_path: str,
    ffmpeg_path: str,
    *,
    audio_format: str,
    timeout_seconds: int,
    preferred_languages: Sequence[str] = (),
    cancel_check: Callable[[], bool] | None = None,
    work_dir: Path | None = None,
) -> tuple[str, str, Path]:
    ffmpeg_exe = _resolve_safe_ffmpeg(ffmpeg_path)
    fmt = audio_format if audio_format in _DIRECT_AUDIO_FORMATS else "flac"
    filename, mime_type, fmt_args = _DIRECT_AUDIO_FORMATS[fmt]
    stream_idx = _direct_select_audio_stream(
        video_path, ffmpeg_exe, preferred_languages=preferred_languages
    )

    own_dir = work_dir is None
    target_dir = (
        work_dir if work_dir is not None else Path(mkdtemp(prefix="whisper-audio-"))
    )
    target_dir.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(30, int(timeout_seconds))
    out_path = target_dir / filename
    stderr_path = target_dir / "ffmpeg.err"
    try:
        _run_ffmpeg_extract_file(
            ffmpeg_exe,
            video_path,
            out_path,
            stderr_path,
            fmt_args=fmt_args,
            stream_index=stream_idx,
            deadline=deadline,
            cancel_check=cancel_check,
        )
        if out_path.stat().st_size > _MAX_DIRECT_AUDIO_BYTES:
            if fmt != "ogg":
                out_path.unlink(missing_ok=True)
                filename, mime_type, ogg_args = _DIRECT_AUDIO_FORMATS["ogg"]
                out_path = target_dir / filename
                _run_ffmpeg_extract_file(
                    ffmpeg_exe,
                    video_path,
                    out_path,
                    stderr_path,
                    fmt_args=ogg_args,
                    stream_index=stream_idx,
                    deadline=deadline,
                    cancel_check=cancel_check,
                )
            if out_path.stat().st_size > _MAX_DIRECT_AUDIO_BYTES:
                raise WhisperRuntimeError(
                    "Extracted audio exceeds the 500 MiB upload limit.",
                    code="invalid_config",
                    status_code=413,
                )
        return filename, mime_type, out_path
    except Exception:
        if own_dir:
            shutil.rmtree(target_dir, ignore_errors=True)
        raise


def _direct_gpu_test(config: Mapping[str, Any], timeout: int) -> dict[str, Any]:
    sid = _resolve_target_gpu_service_id(str(config.get("gpu_service_id") or ""))
    status = get_whisper_gpu_status(sid)
    selected = status.get("selected") if isinstance(status, Mapping) else None
    prepare = (
        selected.get("prepare")
        if isinstance(selected, Mapping)
        and isinstance(selected.get("prepare"), Mapping)
        else None
    )
    image_present = (
        selected.get("image_present") if isinstance(selected, Mapping) else None
    )
    phase = str((prepare or {}).get("phase") or "idle")
    ffmpeg_ver = _direct_probe_ffmpeg(str(config.get("ffmpeg_path") or "ffmpeg"))
    if phase in {"pulling", "starting"} or image_present is False:
        updated = prepare_whisper_gpu_service(sid)
        sel = updated.get("selected") if isinstance(updated, Mapping) else None
        prep = sel.get("prepare") if isinstance(sel, Mapping) else None
        return {
            "ok": False,
            "pending": True,
            "api_mode": "managed_gpu",
            "service_id": sid,
            "server": f"Managed GPU Container ({sid})",
            "version": "",
            "latency_ms": 0,
            "ffmpeg_available": bool(ffmpeg_ver),
            "ffmpeg_version": ffmpeg_ver,
            "message": str(
                (prep or {}).get("message")
                or "Pulling and starting GPU container in the background..."
            ),
            "prepare": prep,
        }

    started = time.monotonic()
    try:
        with _open_managed_gpu_lease({**config, "gpu_service_id": sid}) as lease:
            lease_url = lease.url()
            models = _direct_gpu_fetch_models(lease_url, timeout=max(timeout, 30))
            service_id = lease.service_id or sid
    except Exception:
        _invalidate_gpu_prepare_state(sid)
        raise
    latency_ms = int((time.monotonic() - started) * 1000)
    _set_gpu_prepare_state(
        service_id,
        phase="ready",
        image_present=True,
        percent=100,
        message="GPU container is running and healthy.",
        error="",
    )
    return {
        "ok": True,
        "pending": False,
        "api_mode": "managed_gpu",
        "service_id": service_id,
        "server": f"Managed GPU Container ({service_id})",
        "version": f"{len(models)} models listed" if models else "Connected",
        "latency_ms": latency_ms,
        "ffmpeg_available": bool(ffmpeg_ver),
        "ffmpeg_version": ffmpeg_ver,
        "models_count": len(models),
        "message": (
            f"Connected to managed GPU container {service_id} ({len(models)} models available)."
            if models
            else f"Connected to managed GPU container {service_id}."
        ),
    }


def _reject_unsupported_translate_model(eff_task: str, model: str) -> None:
    model_lower = model.lower()
    if eff_task == "translate" and (
        "turbo" in model_lower or "parakeet" in model_lower
    ):
        raise WhisperRuntimeError(
            f"Model '{model}' does not support speech-to-English translation. "
            "Select a non-turbo Whisper model or transcribe in the original language.",
            code="invalid_config",
            status_code=400,
        )


def _validate_srt_response(content: bytes) -> None:
    if not content or not content.strip():
        return
    text = content.decode("utf-8", errors="replace").lstrip("\ufeff").strip()
    if text and ("-->" not in text or not _SRT_TIMECODE_RE.search(text)):
        raise WhisperRuntimeError(
            "GPU container returned an invalid non-SRT response.",
            code="internal",
            status_code=502,
        )


def _direct_gpu_transcribe(
    video_path: str,
    target_language: str,
    *,
    audio_languages: list[str] | None,
    task: str | None,
    config: Mapping[str, Any],
    timeout: int,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    if not os.path.isfile(video_path):
        raise WhisperRuntimeError(
            f"Video file not found: {video_path}",
            code="invalid_config",
            status_code=400,
        )
    if cancel_check and cancel_check():
        raise WhisperRuntimeError(
            "WhisperAI transcription cancelled.", code="cancelled", status_code=499
        )

    total_budget = max(60, int(timeout))
    deadline = time.monotonic() + total_budget

    def _remaining_seconds() -> float:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise WhisperRuntimeError(
                "WhisperAI GPU transcription timed out.",
                code="timeout",
                status_code=504,
            )
        return rem

    eff_task = task if task in {"transcribe", "translate"} else "transcribe"
    lang_clean = _normalize_whisper_language(target_language)
    norm_audio = [
        norm
        for item in (audio_languages or [])
        if (norm := _normalize_whisper_language(str(item or "")))
    ]
    if not task and norm_audio and lang_clean and lang_clean not in norm_audio:
        if lang_clean == "en":
            eff_task = "translate"
        else:
            raise WhisperRuntimeError(
                f"Whisper GPU transcription cannot translate audio ({', '.join(norm_audio)}) "
                f"directly into '{lang_clean}'. Whisper only translates directly to English; "
                "transcribe in the audio language and use a translator plugin instead.",
                code="unsupported_language",
                status_code=400,
            )

    configured_model = str(config.get("model") or "").strip()
    if configured_model:
        _reject_unsupported_translate_model(eff_task, configured_model)

    preferred_audio_langs = (
        norm_audio
        if eff_task == "translate"
        else ([lang_clean, *norm_audio] if lang_clean else norm_audio)
    )

    if on_progress:
        on_progress({"done": 1, "total": 4, "message": "Extracting audio with ffmpeg"})
    extract_dir = Path(mkdtemp(prefix="whisper-gpu-audio-"))
    try:
        filename, mime_type, audio_source = _direct_extract_audio(
            video_path,
            str(config.get("ffmpeg_path") or "ffmpeg"),
            audio_format=str(config.get("audio_format") or "flac").lower(),
            timeout_seconds=int(max(1, _remaining_seconds())),
            preferred_languages=preferred_audio_langs,
            cancel_check=cancel_check,
            work_dir=extract_dir,
        )
        if cancel_check and cancel_check():
            raise WhisperRuntimeError(
                "WhisperAI transcription cancelled.", code="cancelled", status_code=499
            )

        if on_progress:
            on_progress(
                {"done": 2, "total": 4, "message": "Starting managed GPU container"}
            )
        with _open_managed_gpu_lease(config) as lease:
            lease_url = lease.url().rstrip("/")
            service_id = str(getattr(lease, "service_id", "") or "").strip().lower()
            model = configured_model or _default_gpu_model(service_id)
            _reject_unsupported_translate_model(eff_task, model)

            route = (
                "/audio/translations"
                if eff_task == "translate"
                else "/audio/transcriptions"
            )
            fields: dict[str, str] = {
                "model": model,
                "response_format": "srt",
            }
            if eff_task == "transcribe" and lang_clean:
                fields["language"] = lang_clean
            prompt = str(config.get("initial_prompt") or "").strip()
            if prompt:
                fields["prompt"] = prompt
            temp = config.get("temperature")
            if temp is not None:
                fields["temperature"] = str(temp)
            if service_id == "whisper_gpu_vulkan":
                if "faster-whisper" in model.lower():
                    fields["without_timestamps"] = "false"
            else:
                vad_enabled = bool(config.get("vad_filter", True))
                fields["vad_filter"] = "true" if vad_enabled else "false"

            body = _StreamingMultipartBody(
                fields,
                file_field="file",
                filename=filename,
                mime_type=mime_type,
                file_source=audio_source,
                cancel_check=cancel_check,
            )

            def _post_transcribe() -> bytes:
                if cancel_check and cancel_check():
                    raise WhisperRuntimeError(
                        "WhisperAI transcription cancelled.",
                        code="cancelled",
                        status_code=499,
                    )
                req = urllib.request.Request(
                    f"{lease_url}{route}",
                    data=body,  # type: ignore[arg-type]
                    headers={
                        "Content-Type": body.content_type,
                        "Content-Length": str(len(body)),
                    },
                    method="POST",
                )
                req_timeout = max(5.0, _remaining_seconds())
                if cancel_check is None:
                    with _direct_http_opener().open(req, timeout=req_timeout) as resp:
                        return _read_bounded_response(resp, _MAX_RESPONSE_BYTES)
                return _open_cancellable_request(
                    req,
                    req_timeout=req_timeout,
                    service_id=service_id,
                    cancel_check=cancel_check,
                    remaining_seconds=_remaining_seconds,
                )

            if on_progress:
                on_progress(
                    {"done": 3, "total": 4, "message": f"Transcribing on GPU ({model})"}
                )
            srt_bytes: bytes
            retried = False
            while True:
                try:
                    srt_bytes = _post_transcribe()
                    break
                except urllib.error.HTTPError as exc:
                    detail = exc.read(2048).decode("utf-8", errors="replace").strip()
                    detail_lower = detail.lower()
                    if (
                        exc.code == 404
                        and not retried
                        and (
                            "not installed locally" in detail_lower
                            or "post /v1/models" in detail_lower
                        )
                    ):
                        retried = True
                        if cancel_check and cancel_check():
                            raise WhisperRuntimeError(
                                "WhisperAI transcription cancelled.",
                                code="cancelled",
                                status_code=499,
                            ) from exc
                        if on_progress:
                            on_progress(
                                {
                                    "done": 3,
                                    "total": 4,
                                    "message": f"Downloading GPU model ({model})...",
                                }
                            )
                        install_url = (
                            f"{lease_url}/models/{urllib.parse.quote(model, safe='/')}"
                        )
                        install_req = urllib.request.Request(
                            install_url, data=b"", method="POST"
                        )
                        install_timeout = max(30.0, _remaining_seconds())
                        try:
                            if cancel_check is None:
                                with _direct_http_opener().open(
                                    install_req, timeout=install_timeout
                                ) as install_resp:
                                    _read_bounded_response(
                                        install_resp, _MAX_RESPONSE_BYTES
                                    )
                            else:
                                _open_cancellable_request(
                                    install_req,
                                    req_timeout=install_timeout,
                                    service_id=service_id,
                                    cancel_check=cancel_check,
                                    remaining_seconds=_remaining_seconds,
                                )
                        except WhisperRuntimeError:
                            raise
                        except urllib.error.HTTPError as iexc:
                            idetail = (
                                iexc.read(512).decode("utf-8", errors="replace").strip()
                            )
                            raise WhisperRuntimeError(
                                f"Failed to download GPU model '{model}' (HTTP {iexc.code}): {idetail or iexc.reason}",
                                code="unavailable",
                                status_code=503,
                            ) from iexc
                        except (urllib.error.URLError, TimeoutError, OSError) as iexc:
                            raise WhisperRuntimeError(
                                f"Failed to download GPU model '{model}': {iexc}",
                                code="unavailable",
                                status_code=503,
                            ) from iexc
                        if on_progress:
                            on_progress(
                                {
                                    "done": 3,
                                    "total": 4,
                                    "message": f"Transcribing on GPU ({model})",
                                }
                            )
                        continue
                    raise WhisperRuntimeError(
                        f"GPU container returned HTTP {exc.code}: {detail or exc.reason}",
                        code="internal",
                        status_code=502,
                    ) from exc
                except WhisperRuntimeError:
                    raise
                except (urllib.error.URLError, TimeoutError, OSError) as exc:
                    raise WhisperRuntimeError(
                        f"GPU container transcription failed: {exc}",
                        code="unavailable",
                        status_code=503,
                    ) from exc

            if cancel_check and cancel_check():
                raise WhisperRuntimeError(
                    "WhisperAI transcription cancelled.",
                    code="cancelled",
                    status_code=499,
                )
    finally:
        shutil.rmtree(extract_dir, ignore_errors=True)

    content = srt_bytes or b""
    _validate_srt_response(content)

    if on_progress:
        on_progress({"done": 4, "total": 4, "message": "GPU transcription complete"})
    return {
        "content_b64": base64.b64encode(content).decode("ascii") if content else "",
        "content_sha256": hashlib.sha256(content).hexdigest() if content else "",
        "format": "srt",
        "encoding": "utf-8" if content else None,
        "empty": not bool(content.strip()),
        "task": eff_task,
        "input_language": lang_clean,
        "output_language": lang_clean,
        "model": model,
    }


def test_whisper_connection(draft: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Run live connectivity & capability check via the WhisperAI plugin worker or managed GPU."""
    config, secrets = _merge_draft_config_and_secrets(draft)
    timeout = max(5, min(int(config.get("response_timeout_seconds") or 30), 120))
    if str(config.get("api_mode") or "").strip().lower() == "managed_gpu":
        return _direct_gpu_test(config, timeout)
    return call_transcriber(
        "test",
        {"config": config},
        secrets=secrets,
        endpoint_hint=str(config.get("endpoint") or ""),
        timeout=timeout + 10,
        include_media=bool(str(config.get("custom_model_path") or "").strip()),
    )


def list_whisper_models(draft: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """Fetch live model options (local GGML inventory, managed GPU, or remote server models)."""
    config, secrets = _merge_draft_config_and_secrets(draft)
    timeout = max(5, min(int(config.get("response_timeout_seconds") or 30), 120))
    if str(config.get("api_mode") or "").strip().lower() == "managed_gpu":
        sid = _resolve_target_gpu_service_id(str(config.get("gpu_service_id") or ""))
        status = get_whisper_gpu_status(sid)
        selected = status.get("selected") if isinstance(status, Mapping) else None
        prepare = (
            selected.get("prepare")
            if isinstance(selected, Mapping)
            and isinstance(selected.get("prepare"), Mapping)
            else None
        )
        image_present = (
            selected.get("image_present") if isinstance(selected, Mapping) else None
        )
        phase = str((prepare or {}).get("phase") or "idle")
        if phase in {"pulling", "starting"}:
            raise WhisperRuntimeError(
                str(
                    (prepare or {}).get("message")
                    or "GPU container is still being prepared. Wait until setup completes before fetching models."
                ),
                code="unavailable",
                status_code=503,
            )
        if image_present is False:
            raise WhisperRuntimeError(
                "GPU container image has not been pulled yet. Pull and start the GPU container before fetching models.",
                code="unavailable",
                status_code=503,
            )
        with _open_managed_gpu_lease({**config, "gpu_service_id": sid}) as lease:
            return _direct_gpu_fetch_models(lease.url(), timeout=max(timeout, 30))
    result = call_transcriber(
        "options",
        {"field": "model", "config": config},
        secrets=secrets,
        endpoint_hint=str(config.get("endpoint") or ""),
        timeout=timeout + 10,
        include_media=False,
    )
    return result if isinstance(result, list) else []


def download_whisper_model(
    model: str, draft: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Download a GGML Whisper model, Silero VAD, or custom HTTPS .bin into plugin data."""
    model_name = str(model or "").strip()
    if not model_name:
        raise ValueError("model is required")
    config, secrets = _merge_draft_config_and_secrets(draft)
    if str(config.get("api_mode") or "").strip().lower() == "managed_gpu":
        raise ValueError(
            "Local model downloads are not supported in Managed GPU mode; models are downloaded automatically by the GPU container."
        )
    if isinstance(draft, Mapping) and draft.get("custom_model_name"):
        config = {
            **config,
            "custom_model_name": str(draft["custom_model_name"]).strip(),
        }
    timeout = max(600, int(config.get("transcription_timeout_seconds") or 3600))
    result = call_transcriber(
        "download_model",
        {"model": model_name, "config": config},
        secrets=secrets,
        endpoint_hint=model_name if model_name.startswith("https://") else None,
        timeout=timeout,
        include_media=False,
    )
    return (
        result
        if isinstance(result, dict)
        else {"model": model_name, "downloaded": True}
    )


def delete_whisper_model(
    model: str, draft: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Delete a downloaded GGML Whisper model from the plugin's data directory."""
    model_name = str(model or "").strip()
    if not model_name:
        raise ValueError("model is required")
    config, secrets = _merge_draft_config_and_secrets(draft)
    if str(config.get("api_mode") or "").strip().lower() == "managed_gpu":
        raise ValueError("Local model deletion is not supported in Managed GPU mode.")
    result = call_transcriber(
        "delete_model",
        {"model": model_name, "config": config},
        secrets=secrets,
        timeout=30.0,
        include_media=False,
    )
    return (
        result if isinstance(result, dict) else {"model": model_name, "deleted": True}
    )


def transcribe_video(
    video_path: str,
    target_language: str,
    *,
    audio_languages: list[str] | None = None,
    task: str | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Run transcription for a media file via the active WhisperAI plugin or standalone GPU container."""
    installation = _config_owner_installation()
    if installation is None:
        raise WhisperRuntimeError(
            "WhisperAI plugin is not installed.", code="unavailable", status_code=503
        )
    config, secrets = _effective_config_and_secrets(installation)
    timeout = max(30, int(config.get("transcription_timeout_seconds") or 3600))
    if str(config.get("api_mode") or "").strip().lower() == "managed_gpu":
        return _direct_gpu_transcribe(
            video_path,
            target_language,
            audio_languages=audio_languages,
            task=task,
            config=config,
            timeout=timeout,
            on_progress=on_progress,
            cancel_check=cancel_check,
        )
    request_payload: dict[str, Any] = {
        "video_path": str(video_path),
        "language": str(target_language),
        "audio_languages": list(audio_languages or []),
        "config": config,
    }
    if task in {"transcribe", "translate"}:
        request_payload["task"] = task
    return call_transcriber(
        "transcribe",
        {"request": request_payload},
        secrets=secrets,
        endpoint_hint=str(config.get("endpoint") or ""),
        timeout=timeout + 30,
        include_media=True,
        video_path=video_path,
        on_progress=on_progress,
        cancel_check=cancel_check,
    )


def smoke_test_transcriber(
    validated,
    bundle_path: Path,
    python_path: Path,
    *,
    timeout: float | None = None,
    data_dir: Path | None = None,
) -> None:
    """Start the staged transcriber plugin once and verify handshake + describe()."""
    from provider_hub import datadir
    from provider_hub.runtime.pool import WorkerPool, launcher_spawn
    from provider_hub.runtime.session import SessionLimits, WorkerSession

    manifest = validated.raw
    entry = f"{manifest['entry_module']}:{manifest['entry_class']}"
    resolved = ResolvedTranscriber(
        validated.provider_id, Path(python_path), Path(bundle_path), entry, manifest
    )
    base_dir = (
        Path(data_dir)
        if data_dir is not None
        else Path(mkdtemp(prefix=".whisper-smoke-"))
    )
    base_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = Path(mkdtemp(prefix=".smoke-", dir=base_dir.parent))
    session = None
    try:
        spawn = launcher_spawn(
            lambda: _worker_spec(
                resolved, base_dir, temporary, frozenset(), include_media=False
            ),
            require_sandbox=False,
        )
        limits = (
            SessionLimits()
            if timeout is None
            else SessionLimits(handshake_timeout=float(timeout))
        )
        session = WorkerSession(
            spawn=spawn, kind=TRANSCRIBER, limits=limits, name=validated.provider_id
        )
        session.start()
        handle = session.submit(
            "describe", {}, timeout=min(15.0, float(timeout or 15.0))
        )
        info = _unpack_result(handle.wait(timeout=min(20.0, float(timeout or 20.0))))
        if not isinstance(info, dict):
            raise RuntimeError("Transcriber describe() did not return a dict")
    finally:
        try:
            if session is not None:
                session.close()
        finally:
            process = session.process if session is not None else None
            if process is not None and (
                process.returncode is None
                or (session is not None and not session.teardown_confirmed)
                or not WorkerPool._cleanup_confirmed(process)
            ):
                raise datadir.ProbeWorkerUnconfirmed(
                    "The transcriber check could not stop every process using plugin data"
                )
            datadir.remove(temporary)
            if data_dir is None:
                datadir.remove(base_dir)


def plugin_changed(plugin_id: str) -> None:
    """Close any in-flight or idle transcriber sessions and cancel GPU prepares for ``plugin_id``."""
    _invalidate_gpu_prepare_state(plugin_id, cancel=True)
    with _POOL_LOCK:
        sessions = [
            (key, sess)
            for key, sess in list(_ACTIVE_SESSIONS.items())
            if key.startswith(f"{plugin_id}:")
        ]
    for _, sess in sessions:
        try:
            sess.close()
        except Exception:
            logger.debug("Ignoring transcriber session close error", exc_info=True)


def plugin_activated(plugin_id: str) -> None:
    _WITHDRAWN_PLUGINS.discard(plugin_id)
    plugin_changed(plugin_id)


def plugin_detached(
    plugin_id: str, grace: float | None = None
) -> list[threading.Thread]:
    del grace
    _WITHDRAWN_PLUGINS.add(plugin_id)
    plugin_changed(plugin_id)
    return []
