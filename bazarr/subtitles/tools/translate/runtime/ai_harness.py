# coding=utf-8
"""Host coordinator for the managed AI Harness service (`claude`, `codex`, `opencode`).

Stores per-harness credentials encrypted at rest in `<config_dir>/config/ai_harness_auth.json`,
resolves either a user-configured external harness URL or a managed `ai_harness.v1` container
lease behind `front.py`, syncs the encrypted credentials to the container when a lease opens,
and wires harness connections into `AI Subtitle Translator` via its `openai_compatible` back end.
"""
from __future__ import annotations

import http.client
import json
import logging
import os
import tempfile
import threading
import urllib.parse

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping

from provider_hub import capabilities, endpoints, leases
from provider_hub.runtime import oci
from secret_store.crypto import decrypt_secret, encrypt_secret
from secret_store.scrub import add_runtime_secret_values, scrub_text

logger = logging.getLogger(__name__)

HARNESSES = ("claude", "codex", "opencode")
MANAGED_HARNESS_URL = "http://ai-harness.bazarr.internal:8080/v1"
HARNESS_AUTH_FILENAME = "ai_harness_auth.json"

DEFAULT_MODELS: dict[str, tuple[dict[str, str], ...]] = {
    "claude": (
        {"id": "claude/sonnet", "label": "Claude Sonnet (claude -p)"},
        {"id": "claude/haiku", "label": "Claude Haiku (claude -p)"},
        {"id": "claude/opus", "label": "Claude Opus (claude -p)"},
    ),
    "codex": (
        {"id": "codex/gpt-5.4", "label": "GPT-5.4 (Codex CLI)"},
        {"id": "codex/gpt-5.3-codex", "label": "GPT-5.3 Codex (Codex CLI)"},
        {"id": "codex/o4-mini", "label": "o4-mini (Codex CLI)"},
    ),
    "opencode": (
        {"id": "opencode/big-pickle", "label": "Big Pickle (OpenCode Free)"},
        {"id": "opencode/minimax-m2.5-free", "label": "MiniMax M2.5 Free (OpenCode)"},
        {"id": "opencode/kimi-k2.5-free", "label": "Kimi K2.5 Free (OpenCode)"},
        {"id": "opencode/glm-4.7-free", "label": "GLM 4.7 Free (OpenCode)"},
    ),
}

_SENSITIVE_CRED_KEYS = ("token", "api_key", "openai_api_key", "access_token", "refresh_token", "id_token")
_STORE_LOCK = threading.RLock()


class HarnessNotReadyError(RuntimeError):
    """Raised cleanly without secrets when no external or managed AI Harness can be leased."""


@dataclass(frozen=True)
class HarnessLeaseTarget:
    """Live HTTP coordinates yielded to a translation attempt or probe."""

    root_url: str
    v1_url: str
    api_key: str
    external: bool
    source: str


def _default_config_dir() -> Path:
    from app.get_args import args

    raw = getattr(args, "config_dir", None)
    if raw:
        return Path(raw)
    return Path(os.environ.get("BAZARR_CONFIG_DIR") or "/config")


def auth_store_path(config_dir: Path | str | None = None) -> Path:
    base = Path(config_dir) if config_dir is not None else _default_config_dir()
    return base / "config" / HARNESS_AUTH_FILENAME


def is_managed_harness_url(url: Any) -> bool:
    if not isinstance(url, str):
        return False
    return url.strip().rstrip("/").lower() == MANAGED_HARNESS_URL.rstrip("/").lower()


def harness_for_model(model: Any) -> str | None:
    if not isinstance(model, str):
        return None
    prefix, _, _ = model.strip().lower().partition("/")
    return prefix if prefix in HARNESSES else None


def _register_sensitive_values(payload: Any) -> None:
    found: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, Mapping):
            for key, val in node.items():
                if str(key).lower() in _SENSITIVE_CRED_KEYS and isinstance(val, str) and len(val) >= 8:
                    found.append(val)
                else:
                    walk(val)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    if found:
        add_runtime_secret_values(found)


def _read_auth_doc(config_dir: Path | str | None = None) -> dict[str, Any]:
    path = auth_store_path(config_dir)
    if not path.is_file():
        return {"harnesses": {}}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"harnesses": {}}
    if not isinstance(doc, dict):
        return {"harnesses": {}}
    raw_harnesses = doc.get("harnesses")
    return {"harnesses": dict(raw_harnesses) if isinstance(raw_harnesses, Mapping) else {}}


def _write_auth_doc(doc: Mapping[str, Any], config_dir: Path | str | None = None) -> None:
    path = auth_store_path(config_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(doc, indent=2, sort_keys=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".ai-harness-auth-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(raw)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def load_harness_credentials(harness: str, *, config_dir: Path | str | None = None) -> dict[str, Any] | None:
    if harness not in HARNESSES:
        raise ValueError(f"unknown harness: {harness}")
    with _STORE_LOCK:
        doc = _read_auth_doc(config_dir)
        entry = doc["harnesses"].get(harness)
        if not isinstance(entry, Mapping):
            return None
        ciphertext = entry.get("payload")
        if not isinstance(ciphertext, str) or not ciphertext:
            return None
        try:
            plaintext = decrypt_secret(ciphertext)
            payload = json.loads(plaintext)
        except ValueError:
            logger.warning("Stored AI Harness credentials for %s could not be decrypted", harness)
            return None
        if not isinstance(payload, dict):
            return None
        _register_sensitive_values(payload)
        return payload


def save_harness_credentials(harness: str, payload: Mapping[str, Any], *, config_dir: Path | str | None = None) -> None:
    if harness not in HARNESSES:
        raise ValueError(f"unknown harness: {harness}")
    clean = dict(payload)
    _register_sensitive_values(clean)
    from secret_store import persist_master_key

    try:
        persist_master_key()
    except ValueError:
        raise HarnessNotReadyError("Could not persist the encryption master key. Try again.") from None
    sealed = encrypt_secret(json.dumps(clean, sort_keys=True))
    with _STORE_LOCK:
        doc = _read_auth_doc(config_dir)
        doc["harnesses"][harness] = {
            "method": str(clean.get("method") or "token"),
            "payload": sealed,
        }
        _write_auth_doc(doc, config_dir)


def clear_harness_credentials(harness: str, *, config_dir: Path | str | None = None) -> None:
    if harness not in HARNESSES:
        raise ValueError(f"unknown harness: {harness}")
    with _STORE_LOCK:
        doc = _read_auth_doc(config_dir)
        if harness in doc["harnesses"]:
            del doc["harnesses"][harness]
            _write_auth_doc(doc, config_dir)


def _strip_v1(url: str) -> tuple[str, str]:
    clean = url.strip().rstrip("/")
    if clean.lower().endswith("/v1"):
        root = clean[:-3].rstrip("/")
        return root, f"{root}/v1"
    return clean, f"{clean}/v1"


def _http_json(
    method: str,
    url: str,
    *,
    body: Mapping[str, Any] | None = None,
    bearer: str = "",
    timeout: float = 15.0,
) -> tuple[int, dict[str, Any]]:
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if not host or parsed.scheme not in ("http", "https"):
        raise HarnessNotReadyError("AI Harness URL must use http:// or https://")
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(host, port, timeout=timeout)
    try:
        headers = {"Connection": "close"}
        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(raw))
        conn.request(method, path, body=raw, headers=headers)
        resp = conn.getresponse()
        data = resp.read(2 * 1024 * 1024)
    except OSError as error:
        raise HarnessNotReadyError(f"Could not reach AI Harness ({scrub_text(type(error).__name__)})") from None
    finally:
        conn.close()
    try:
        decoded = json.loads(data.decode("utf-8")) if data else {}
    except (UnicodeDecodeError, ValueError):
        decoded = {}
    return resp.status, decoded if isinstance(decoded, dict) else {}


def _sync_credentials_to_target(
    target: HarnessLeaseTarget,
    harnesses: tuple[str, ...],
    *,
    config_dir: Path | str | None = None,
) -> None:
    for h in harnesses:
        creds = load_harness_credentials(h, config_dir=config_dir)
        if not creds:
            continue
        status, payload = _http_json(
            "POST",
            f"{target.root_url}/auth/{h}/sync",
            body=creds,
            bearer=target.api_key if target.external else "",
            timeout=10.0,
        )
        if status >= 400:
            msg = str(((payload.get("error") or {}).get("message")) or f"HTTP {status}")
            raise HarnessNotReadyError(f"AI Harness credential sync failed: {scrub_text(msg)}")


@contextmanager
def open_translation_lease(
    harness_or_model: str | None = None,
    *,
    sync_all: bool = False,
    settings=None,
    config_dir: Path | str | None = None,
) -> Iterator[HarnessLeaseTarget]:
    """Resolve an external URL or open a managed ``ai_harness.v1`` lease and sync credentials."""
    selected = None
    if harness_or_model:
        selected = harness_or_model if harness_or_model in HARNESSES else harness_for_model(harness_or_model)
    to_sync = HARNESSES if (sync_all or selected is None) else (selected,)

    ext_url, ext_source = endpoints.ai_harness_url_source(settings)
    if ext_url:
        root_url, v1_url = _strip_v1(ext_url)
        token = endpoints.ai_harness_token(settings)
        target = HarnessLeaseTarget(root_url=root_url, v1_url=v1_url, api_key=token, external=True, source=ext_source)
        _sync_credentials_to_target(target, to_sync, config_dir=config_dir)
        yield target
        return

    lease = leases.open_managed(capabilities.AI_HARNESS, "ai_translator")
    if lease is None:
        raise HarnessNotReadyError(
            "AI Harness is not ready. Install the AI Harness service plugin in Plugin Hub (with "
            "BAZARR_MANAGED_CONTAINERS=true), or set an External AI Harness URL below."
        )
    try:
        root_url, v1_url = _strip_v1(lease.url())
        target = HarnessLeaseTarget(root_url=root_url, v1_url=v1_url, api_key="", external=False, source="managed")
        _sync_credentials_to_target(target, to_sync, config_dir=config_dir)
        yield target
    finally:
        lease.close()


@contextmanager
def leased_connection(
    connection_cfg: dict[str, Any] | None,
    secrets: dict[str, str],
) -> Iterator[None]:
    """Rewrite a sentinel AI Harness connection URL to a live lease URL for the duration of one call."""
    if not isinstance(connection_cfg, dict) or connection_cfg.get("type") != "openai_compatible":
        yield
        return
    conn_settings = connection_cfg.get("settings")
    if not isinstance(conn_settings, dict) or not is_managed_harness_url(conn_settings.get("base_url")):
        yield
        return
    model = conn_settings.get("model")
    with open_translation_lease(model) as target:
        conn_settings["base_url"] = target.v1_url
        if target.api_key:
            secrets["api_key"] = target.api_key
        elif not secrets.get("api_key"):
            secrets["api_key"] = "managed-lease"
        yield


def harness_ports(settings=None) -> frozenset[int]:
    """Return TCP ports needed by a translator worker calling a managed or external AI Harness."""
    from urllib.parse import urlsplit

    from provider_hub.runtime import front as front_server

    ports = {front_server.FRONT_PORT}
    ext_url, _ = endpoints.ai_harness_url_source(settings)
    if ext_url:
        try:
            parts = urlsplit(ext_url)
            port = parts.port or (443 if parts.scheme == "https" else 80)
            if 1 <= port <= 65535:
                ports.add(port)
        except ValueError:
            pass
    return frozenset(ports)


def save_external_config(url: Any, token: Any = None, *, clear_token: bool = False) -> dict[str, Any]:
    from app.config import settings, write_config

    if url is None:
        raw_url = ""
    elif isinstance(url, str):
        raw_url = url.strip()
    else:
        raise ValueError("External AI Harness URL must be a string")

    if raw_url:
        normalized = endpoints.normalize_endpoint_url(raw_url)
        if not normalized:
            raise ValueError("External AI Harness URL must start with http:// or https://")
        clean_url = normalized.rstrip("/")
    else:
        clean_url = ""

    if token is not None and not isinstance(token, str):
        raise ValueError("External AI Harness bearer token must be a string")
    clean_token = token.strip() if isinstance(token, str) else ""

    section = settings.endpoints
    prev_url = getattr(section, endpoints.AI_HARNESS_SETTING_KEY, "")
    prev_token = getattr(section, endpoints.AI_HARNESS_TOKEN_SETTING_KEY, "")
    try:
        setattr(section, endpoints.AI_HARNESS_SETTING_KEY, clean_url)
        if clear_token:
            setattr(section, endpoints.AI_HARNESS_TOKEN_SETTING_KEY, "")
        elif clean_token:
            if len(clean_token) >= 8:
                add_runtime_secret_values([clean_token])
            setattr(section, endpoints.AI_HARNESS_TOKEN_SETTING_KEY, clean_token)
        saved = write_config()
    except Exception:
        setattr(section, endpoints.AI_HARNESS_SETTING_KEY, prev_url)
        setattr(section, endpoints.AI_HARNESS_TOKEN_SETTING_KEY, prev_token)
        raise RuntimeError("Could not save AI Harness settings.") from None

    if saved is not True:
        setattr(section, endpoints.AI_HARNESS_SETTING_KEY, prev_url)
        setattr(section, endpoints.AI_HARNESS_TOKEN_SETTING_KEY, prev_token)
        raise RuntimeError("Could not save AI Harness settings to config.yaml.")

    return {"external_url": clean_url, "has_token": bool(endpoints.ai_harness_token(settings))}


def save_harness_token(
    harness: str,
    payload: Mapping[str, Any],
    *,
    config_dir: Path | str | None = None,
) -> dict[str, Any]:
    if harness not in HARNESSES:
        raise ValueError(f"unknown harness: {harness}")
    if harness == "claude":
        token = str(payload.get("token") or "").strip()
        if not token:
            raise ValueError("Token is required")
        method = str(payload.get("auth_type") or "").strip()
        if not method:
            method = "oauth" if token.startswith("sk-ant-oat") else "api_key"
        cred: dict[str, Any] = {"method": method, "token": token}
    elif harness == "codex":
        if "auth_json" in payload and payload["auth_json"] not in (None, ""):
            raw_auth = payload["auth_json"]
            parsed = json.loads(raw_auth) if isinstance(raw_auth, str) else raw_auth
            if not isinstance(parsed, dict) or not parsed:
                raise ValueError("auth_json must be a non-empty JSON object")
            cred = {"method": "auth_json", "auth_json": parsed}
        else:
            api_key = str(payload.get("api_key") or payload.get("token") or "").strip()
            if not api_key:
                raise ValueError("Codex API key or auth.json is required")
            cred = {"method": "api_key", "token": api_key}
    else:
        api_key = str(payload.get("api_key") or payload.get("token") or "").strip()
        mode = str(payload.get("mode") or "zen").strip().lower()
        if mode not in ("zen", "go", "api_key"):
            raise ValueError("OpenCode mode must be zen, go, or api_key")
        if not api_key:
            raise ValueError("API key is required")
        cred = {"method": mode, "mode": mode, "token": api_key}

    save_harness_credentials(harness, cred, config_dir=config_dir)
    return {"harness": harness, "authenticated": True, "method": cred["method"]}


def start_device_auth(harness: str, *, config_dir: Path | str | None = None) -> dict[str, Any]:
    if harness != "codex":
        raise ValueError("Device code sign-in is currently supported for Codex CLI.")
    with open_translation_lease("codex", config_dir=config_dir) as target:
        status, payload = _http_json(
            "POST",
            f"{target.root_url}/auth/codex/start",
            body={},
            bearer=target.api_key if target.external else "",
            timeout=20.0,
        )
    if status >= 400:
        msg = str(((payload.get("error") or {}).get("message")) or f"HTTP {status}")
        raise HarnessNotReadyError(scrub_text(msg))
    return payload


def poll_device_auth(harness: str, session_id: str, *, config_dir: Path | str | None = None) -> dict[str, Any]:
    if harness != "codex":
        raise ValueError("Device code sign-in is currently supported for Codex CLI.")
    with open_translation_lease("codex", config_dir=config_dir) as target:
        status, payload = _http_json(
            "GET",
            f"{target.root_url}/auth/codex/status/{urllib.parse.quote(session_id, safe='')}",
            bearer=target.api_key if target.external else "",
            timeout=15.0,
        )
    if status >= 400:
        msg = str(((payload.get("error") or {}).get("message")) or f"HTTP {status}")
        raise HarnessNotReadyError(scrub_text(msg))
    bundle = payload.pop("auth_bundle", None)
    if payload.get("status") == "complete" and isinstance(bundle, Mapping):
        save_harness_credentials("codex", bundle, config_dir=config_dir)
    return payload


def clear_harness_auth(harness: str, *, config_dir: Path | str | None = None) -> dict[str, Any]:
    clear_harness_credentials(harness, config_dir=config_dir)
    try:
        with open_translation_lease(harness, config_dir=config_dir) as target:
            _http_json(
                "DELETE",
                f"{target.root_url}/auth/{harness}",
                bearer=target.api_key if target.external else "",
                timeout=10.0,
            )
    except HarnessNotReadyError:
        pass
    return {"cleared": harness}


def connect_harness_backend(
    harness: str,
    model: str | None = None,
    *,
    service=None,
) -> dict[str, Any]:
    """Create or update an enabled `openai_compatible` connection targeting the AI Harness."""
    if harness not in HARNESSES:
        raise ValueError(f"unknown harness: {harness}")
    if model is not None and not isinstance(model, str):
        raise ValueError("Model must be a string")
    chosen_model = (model or DEFAULT_MODELS[harness][0]["id"]).strip()
    if harness_for_model(chosen_model) != harness:
        raise ValueError(f"Model must start with {harness}/")

    if service is None:
        from api.translation.translation import get_service

        service = get_service()

    snap = service.snapshot()
    ai_instance = next((item for item in (snap.get("instances") or []) if item.get("plugin_id") == "ai_translator"), None)
    if ai_instance is None:
        raise HarnessNotReadyError("Install AI Subtitle Translator in Plugin Hub before connecting a harness.")

    existing = None
    for conn in ai_instance.get("connections") or []:
        vals = conn.get("values") or {}
        if conn.get("backend_type") == "openai_compatible" and is_managed_harness_url(vals.get("base_url")):
            if harness_for_model(conn.get("model") or vals.get("model")) == harness:
                existing = conn
                break

    if existing is not None:
        return service.update_connection(
            existing["id"],
            {
                "expected_revision": existing["revision"],
                "enabled": True,
                "values": {"model": chosen_model, "parallel_batches": 1},
                "accept_destinations": [MANAGED_HARNESS_URL],
            },
        )
    return service.create_connection(
        ai_instance["id"],
        {
            "backend_type": "openai_compatible",
            "enabled": True,
            "values": {
                "preset": "custom",
                "base_url": MANAGED_HARNESS_URL,
                "model": chosen_model,
                "parallel_batches": 1,
                "price_input_per_million": 0.0,
                "price_output_per_million": 0.0,
            },
            "accept_destinations": [MANAGED_HARNESS_URL],
        },
    )


def get_harness_status(*, settings=None, config_dir: Path | str | None = None, service=None) -> dict[str, Any]:
    from provider_hub.state import load_state

    ext_url, ext_source = endpoints.ai_harness_url_source(settings)
    has_ext_token = bool(endpoints.ai_harness_token(settings))
    offer = oci.offer_status()

    hub_state = load_state()
    installations = hub_state.get("installations") or {}
    harness_row = None
    for pid, row in installations.items():
        if not isinstance(row, Mapping):
            continue
        manifest = row.get("manifest") if isinstance(row.get("manifest"), Mapping) else {}
        if pid == "ai_harness" or capabilities.AI_HARNESS in (manifest.get("provides") or ()):
            harness_row = row
            break

    managed_svc = leases.managed_service_for(capabilities.AI_HARNESS)
    managed_installed = harness_row is not None and harness_row.get("state") == "active"
    managed_ready = managed_svc is not None and managed_svc.ready()

    connections_by_harness: dict[str, dict[str, Any] | None] = {h: None for h in HARNESSES}
    try:
        if service is None:
            from api.translation.translation import get_service

            service = get_service()
        snap = service.snapshot()
        ai_inst = next((item for item in (snap.get("instances") or []) if item.get("plugin_id") == "ai_translator"), None)
        if ai_inst is not None:
            for conn in ai_inst.get("connections") or []:
                vals = conn.get("values") or {}
                if conn.get("backend_type") == "openai_compatible" and is_managed_harness_url(vals.get("base_url")):
                    h = harness_for_model(conn.get("model") or vals.get("model"))
                    if h and connections_by_harness[h] is None:
                        connections_by_harness[h] = {
                            "id": conn.get("id"),
                            "model": conn.get("model") or vals.get("model"),
                            "enabled": bool(conn.get("enabled")),
                        }
    except Exception:
        logger.debug("Could not read translator connections for harness status", exc_info=True)

    harnesses_out: dict[str, Any] = {}
    for h in HARNESSES:
        cred = load_harness_credentials(h, config_dir=config_dir)
        harnesses_out[h] = {
            "authenticated": bool(cred and cred.get("method")),
            "method": str(cred.get("method")) if cred and cred.get("method") else None,
            "models": list(DEFAULT_MODELS[h]),
            "connection": connections_by_harness[h],
        }

    return {
        "external_url": ext_url,
        "external_source": ext_source,
        "has_external_token": has_ext_token,
        "managed_containers_available": bool(offer.available),
        "managed_containers_reason": offer.reason,
        "managed_service_installed": managed_installed,
        "managed_service_ready": managed_ready,
        "ready": bool(ext_url or managed_ready),
        "sentinel_url": MANAGED_HARNESS_URL,
        "harnesses": harnesses_out,
    }
