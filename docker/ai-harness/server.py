# coding=utf-8
"""Standalone OpenAI-compatible HTTP shim for CLI coding harnesses.

Runs Claude Code (``claude -p``), OpenAI Codex CLI (``codex exec``), and OpenCode
(``opencode run``) inside isolated per-request temporary directories with all shell,
file, hook, MCP, and auto-update features disabled. Accepts OpenAI-style chat
completion requests as well as guided authentication endpoints so credentials can
live encrypted in Bazarr+ and be synced to ephemeral containers at lease open.
"""
from __future__ import annotations

import hmac
import http.server
import json
import logging
import os
import re
import secrets
import shutil
import signal
import socketserver
import subprocess
import tempfile
import threading
import time
import uuid

from pathlib import Path
from typing import Any, Callable, Mapping

logger = logging.getLogger("bazarr_ai_harness")

HARNESSES = ("claude", "codex", "opencode")
VERSION = "1.0.0"

CURATED_MODELS: tuple[dict[str, str], ...] = (
    {"id": "claude/sonnet", "harness": "claude", "name": "Claude Sonnet (claude -p)"},
    {"id": "claude/haiku", "harness": "claude", "name": "Claude Haiku (claude -p)"},
    {"id": "claude/opus", "harness": "claude", "name": "Claude Opus (claude -p)"},
    {"id": "codex/gpt-5.4", "harness": "codex", "name": "GPT-5.4 (Codex CLI)"},
    {"id": "codex/gpt-5.3-codex", "harness": "codex", "name": "GPT-5.3 Codex (Codex CLI)"},
    {"id": "codex/o4-mini", "harness": "codex", "name": "o4-mini (Codex CLI)"},
    {"id": "opencode/big-pickle", "harness": "opencode", "name": "Big Pickle (OpenCode Free)"},
    {"id": "opencode/minimax-m2.5-free", "harness": "opencode", "name": "MiniMax M2.5 Free (OpenCode)"},
    {"id": "opencode/kimi-k2.5-free", "harness": "opencode", "name": "Kimi K2.5 Free (OpenCode)"},
    {"id": "opencode/glm-4.7-free", "harness": "opencode", "name": "GLM 4.7 Free (OpenCode)"},
)

MAX_BODY_BYTES = 4 * 1024 * 1024
DEVICE_SESSION_TTL = 900.0
_SAFE_SESSION_RE = re.compile(r"\A[A-Za-z0-9_-]{8,64}\Z")
_MODEL_RE = re.compile(r"\A(claude|codex|opencode)/([A-Za-z0-9][A-Za-z0-9._:-]{0,127})\Z")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_URL_RE = re.compile(r"https://[^\s\"'<>]+")
_CODE_RE = re.compile(r"\b([A-Z0-9]{4,8}-[A-Z0-9]{4,8})\b")

_SAFE_BASE_ENV_KEYS = (
    "PATH",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "NODE_EXTRA_CA_CERTS",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "TZ",
)


class HarnessHttpError(Exception):
    """Structured HTTP error returned as OpenAI-compatible JSON."""

    def __init__(self, status: int, message: str, *, error_type: str = "invalid_request_error", code: str | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.error_type = error_type
        self.code = code or error_type


def _clean_base_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {k: os.environ[k] for k in _SAFE_BASE_ENV_KEYS if k in os.environ}
    if extra:
        env.update(extra)
    return env


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _extract_messages(messages: Any) -> tuple[str, str]:
    if not isinstance(messages, list) or not messages:
        raise HarnessHttpError(400, "messages must be a non-empty list")
    system_parts: list[str] = []
    prompt_parts: list[str] = []
    for entry in messages:
        if not isinstance(entry, Mapping):
            raise HarnessHttpError(400, "each message must be an object")
        role = str(entry.get("role") or "user").strip().lower()
        content = entry.get("content")
        if isinstance(content, list):
            chunks = [
                str(part.get("text") or "")
                for part in content
                if isinstance(part, Mapping) and part.get("type") in ("text", "input_text")
            ]
            text = "\n".join(c for c in chunks if c)
        elif isinstance(content, str):
            text = content
        else:
            text = ""
        if role == "system":
            if text:
                system_parts.append(text)
        else:
            if len(messages) > 1 and role != "user":
                prompt_parts.append(f"[{role}]\n{text}")
            elif text:
                prompt_parts.append(text)
    system_text = "\n\n".join(system_parts).strip()
    user_text = "\n\n".join(prompt_parts).strip()
    if not user_text and not system_text:
        raise HarnessHttpError(400, "messages contain no text content")
    if not user_text:
        user_text = system_text
        system_text = ""
    return system_text, user_text


def _extract_schema(response_format: Any) -> dict[str, Any] | None:
    if not isinstance(response_format, Mapping):
        return None
    if response_format.get("type") == "json_schema":
        js = response_format.get("json_schema")
        if isinstance(js, Mapping) and isinstance(js.get("schema"), Mapping):
            return dict(js["schema"])
    return None


def _kill_proc_tree(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            return
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.05)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        pass


def _run_subprocess(
    argv: list[str],
    *,
    env: Mapping[str, str],
    cwd: Path,
    stdin_text: str,
    timeout: float,
) -> tuple[int, str, str]:
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            env=dict(env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except FileNotFoundError as error:
        raise HarnessHttpError(503, f"CLI binary is not installed: {argv[0]}", error_type="service_unavailable") from error
    except OSError as error:
        raise HarnessHttpError(502, f"failed to start CLI process: {type(error).__name__}", error_type="server_error") from error
    try:
        out_b, err_b = proc.communicate(stdin_text.encode("utf-8"), timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_proc_tree(proc)
        raise HarnessHttpError(504, "CLI request timed out", error_type="timeout") from None
    except BaseException:
        _kill_proc_tree(proc)
        raise
    stdout = out_b.decode("utf-8", errors="replace").strip()
    stderr = err_b.decode("utf-8", errors="replace").strip()
    return int(proc.returncode or 0), stdout, stderr


def _parse_claude_output(stdout: str, stderr: str, returncode: int) -> tuple[str, dict[str, int]]:
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    if returncode != 0:
        detail = _first_error_line(stdout, stderr) or f"claude exited with code {returncode}"
        status = 401 if _looks_unauthenticated(detail) else 502
        raise HarnessHttpError(status, detail)
    if not stdout:
        raise HarnessHttpError(502, "claude returned empty output")
    try:
        doc = json.loads(stdout)
    except json.JSONDecodeError:
        return stdout, usage
    if isinstance(doc, dict):
        if doc.get("is_error") is True:
            detail = str(doc.get("result") or doc.get("error") or "claude returned an error")
            status = 401 if _looks_unauthenticated(detail) else 502
            raise HarnessHttpError(status, detail)
        u = doc.get("usage")
        if isinstance(u, dict):
            pt = int(u.get("input_tokens") or 0)
            ct = int(u.get("output_tokens") or 0)
            usage = {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct}
        result = doc.get("result")
        if isinstance(result, str):
            return result, usage
    return stdout, usage


def _parse_codex_output(stdout: str, stderr: str, returncode: int) -> tuple[str, dict[str, int]]:
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    texts: list[str] = []
    error_msgs: list[str] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            texts.append(line)
            continue
        if not isinstance(ev, dict):
            continue
        ev_type = str(ev.get("type") or "")
        if ev_type == "item.completed":
            item = ev.get("item")
            if isinstance(item, dict) and item.get("type") in ("agent_message", "assistant_message", "message"):
                text = item.get("text") or item.get("content")
                if isinstance(text, str) and text:
                    texts.append(text)
        elif ev_type == "turn.completed":
            u = ev.get("usage")
            if isinstance(u, dict):
                pt = int(u.get("input_tokens") or 0)
                ct = int(u.get("output_tokens") or 0)
                usage = {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct}
        elif ev_type in ("error", "turn.failed"):
            msg = ev.get("message") or (ev.get("error") or {}).get("message") if isinstance(ev.get("error"), dict) else ev.get("message")
            if isinstance(msg, str) and msg:
                error_msgs.append(msg)
    if returncode != 0:
        detail = "; ".join(error_msgs) or _first_error_line(stdout, stderr) or f"codex exited with code {returncode}"
        status = 401 if _looks_unauthenticated(detail) else 502
        raise HarnessHttpError(status, detail)
    if texts:
        return "\n".join(texts).strip(), usage
    if stdout:
        return stdout, usage
    raise HarnessHttpError(502, "codex returned empty output")


def _parse_opencode_output(stdout: str, stderr: str, returncode: int) -> tuple[str, dict[str, int]]:
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    texts: list[str] = []
    error_msgs: list[str] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            texts.append(line)
            continue
        if not isinstance(ev, dict):
            continue
        ev_type = str(ev.get("type") or "")
        if ev_type == "text":
            part = ev.get("part")
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                texts.append(part["text"])
            elif isinstance(ev.get("text"), str):
                texts.append(ev["text"])
        elif ev_type == "step_finish":
            part = ev.get("part")
            if isinstance(part, dict) and isinstance(part.get("tokens"), dict):
                tok = part["tokens"]
                pt = int(tok.get("input") or 0)
                ct = int(tok.get("output") or 0)
                usage = {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct}
        elif ev_type == "error":
            err = ev.get("error")
            msg = err.get("message") if isinstance(err, dict) else (err or ev.get("message"))
            if isinstance(msg, str) and msg:
                error_msgs.append(msg)
    if returncode != 0:
        detail = "; ".join(error_msgs) or _first_error_line(stdout, stderr) or f"opencode exited with code {returncode}"
        status = 401 if _looks_unauthenticated(detail) else 502
        raise HarnessHttpError(status, detail)
    if texts:
        return "".join(texts).strip(), usage
    if stdout:
        return stdout, usage
    raise HarnessHttpError(502, "opencode returned empty output")


def _first_error_line(stdout: str, stderr: str) -> str:
    for blob in (stderr, stdout):
        for line in _strip_ansi(blob).splitlines():
            clean = line.strip()
            if clean:
                return clean[:240]
    return ""


def _looks_unauthenticated(detail: str) -> bool:
    low = detail.lower()
    return any(tok in low for tok in ("unauthorized", "authentication", "not logged in", "api key", "invalid token", "oauth"))


class _DeviceAuthSession:
    """Tracks one interactive device-code login subprocess for Codex CLI."""

    def __init__(self, session_id: str, codex_bin: str, session_home: Path) -> None:
        self.session_id = session_id
        self.codex_bin = codex_bin
        self.session_home = session_home
        self.created_at = time.monotonic()
        self.lock = threading.Lock()
        self.status = "pending"
        self.verification_url: str | None = None
        self.user_code: str | None = None
        self.error: str | None = None
        self.auth_bundle: dict[str, Any] | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._ready_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self.session_home.mkdir(parents=True, exist_ok=True)
        os.chmod(self.session_home, 0o700)
        env = _clean_base_env({
            "HOME": str(self.session_home),
            "CODEX_HOME": str(self.session_home / ".codex"),
        })
        (self.session_home / ".codex").mkdir(parents=True, exist_ok=True)
        os.chmod(self.session_home / ".codex", 0o700)
        try:
            self._proc = subprocess.Popen(
                [self.codex_bin, "login", "--device-auth"],
                cwd=str(self.session_home),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as error:
            self.status = "failed"
            self.error = f"could not launch codex login: {type(error).__name__}"
            self._ready_event.set()
            return
        self._thread = threading.Thread(target=self._watch, daemon=True)
        self._thread.start()
        self._ready_event.wait(timeout=8.0)

    def _watch(self) -> None:
        proc = self._proc
        assert proc is not None
        collected: list[str] = []
        try:
            stream = proc.stdout
            if stream is not None:
                while True:
                    line_b = stream.readline()
                    if not line_b:
                        break
                    clean = _strip_ansi(line_b.decode("utf-8", errors="replace"))
                    collected.append(clean)
                    with self.lock:
                        if self.verification_url is None:
                            m_url = _URL_RE.search(clean)
                            if m_url:
                                self.verification_url = m_url.group(0)
                        if self.user_code is None:
                            m_code = _CODE_RE.search(clean)
                            if m_code:
                                self.user_code = m_code.group(1)
                        if self.verification_url and self.user_code:
                            self._ready_event.set()
            rc = proc.wait()
            auth_file = self.session_home / ".codex" / "auth.json"
            if rc == 0 and auth_file.is_file():
                bundle = json.loads(auth_file.read_text(encoding="utf-8"))
                with self.lock:
                    self.auth_bundle = bundle
                    self.status = "complete"
            else:
                with self.lock:
                    self.status = "failed"
                    self.error = _first_error_line("", "\n".join(collected)) or f"device login exited with code {rc}"
        except Exception as error:
            with self.lock:
                self.status = "failed"
                self.error = type(error).__name__
        finally:
            self._ready_event.set()

    def close(self) -> None:
        if self._proc is not None:
            _kill_proc_tree(self._proc)
        shutil.rmtree(self.session_home, ignore_errors=True)


class HarnessState:
    """Thread-safe credentials, concurrency gate, and binary discovery for the shim."""

    def __init__(
        self,
        *,
        state_dir: Path | None = None,
        claude_bin: str | None = None,
        codex_bin: str | None = None,
        opencode_bin: str | None = None,
        max_concurrent: int | None = None,
        request_timeout: float | None = None,
        bearer_token: str | None = None,
        runner: Callable[..., tuple[int, str, str]] | None = None,
    ) -> None:
        self.state_dir = state_dir or Path(os.environ.get("HARNESS_STATE_DIR") or "/tmp/harness-state")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.claude_bin = claude_bin or os.environ.get("CLAUDE_BIN") or "claude"
        self.codex_bin = codex_bin or os.environ.get("CODEX_BIN") or "codex"
        self.opencode_bin = opencode_bin or os.environ.get("OPENCODE_BIN") or "opencode"
        concurrency = int(max_concurrent if max_concurrent is not None else os.environ.get("HARNESS_MAX_CONCURRENT") or "2")
        self._sem = threading.Semaphore(max(1, concurrency))
        self.request_timeout = float(request_timeout if request_timeout is not None else os.environ.get("HARNESS_REQUEST_TIMEOUT") or "240")
        self._bearer_token = (bearer_token if bearer_token is not None else os.environ.get("HARNESS_BEARER_TOKEN") or "").strip()
        self._runner = runner or _run_subprocess
        self._lock = threading.RLock()
        self._creds: dict[str, dict[str, Any]] = {}
        self._device_sessions: dict[str, _DeviceAuthSession] = {}

    def check_bearer(self, header: str) -> bool:
        if not self._bearer_token:
            return True
        scheme, _, value = (header or "").partition(" ")
        if scheme.lower() != "bearer" or not value:
            return False
        return hmac.compare_digest(value.strip().encode("utf-8"), self._bearer_token.encode("utf-8"))

    def binary_for(self, harness: str) -> str:
        return {"claude": self.claude_bin, "codex": self.codex_bin, "opencode": self.opencode_bin}[harness]

    def binary_available(self, harness: str) -> bool:
        binary = self.binary_for(harness)
        return os.path.isabs(binary) and os.path.isfile(binary) or shutil.which(binary) is not None

    def set_credentials(self, harness: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        if harness not in HARNESSES:
            raise HarnessHttpError(404, f"unknown harness: {harness}")
        clean = dict(payload)
        with self._lock:
            self._creds[harness] = clean
        return self._public_status(harness, clean)

    def clear_credentials(self, harness: str) -> None:
        if harness not in HARNESSES:
            raise HarnessHttpError(404, f"unknown harness: {harness}")
        with self._lock:
            self._creds.pop(harness, None)

    def _public_status(self, harness: str, cred: Mapping[str, Any] | None) -> dict[str, Any]:
        method = str((cred or {}).get("method") or "") or None
        return {
            "authenticated": bool(cred and method),
            "method": method,
            "binary_available": self.binary_available(harness),
        }

    def auth_status(self) -> dict[str, Any]:
        with self._lock:
            snap = {h: dict(self._creds[h]) if h in self._creds else None for h in HARNESSES}
        return {"harnesses": {h: self._public_status(h, snap[h]) for h in HARNESSES}}

    def models_payload(self) -> dict[str, Any]:
        status = self.auth_status()["harnesses"]
        now = int(time.time())
        return {
            "object": "list",
            "data": [
                {
                    "id": item["id"],
                    "object": "model",
                    "created": now,
                    "owned_by": item["harness"],
                    "harness": item["harness"],
                    "name": item["name"],
                    "authenticated": status[item["harness"]]["authenticated"],
                }
                for item in CURATED_MODELS
            ],
        }

    def _prune_sessions(self) -> None:
        now = time.monotonic()
        expired = [sid for sid, sess in self._device_sessions.items() if now - sess.created_at > DEVICE_SESSION_TTL]
        for sid in expired:
            sess = self._device_sessions.pop(sid, None)
            if sess is not None:
                sess.close()

    def start_codex_device_auth(self) -> dict[str, Any]:
        if not self.binary_available("codex"):
            raise HarnessHttpError(503, "Codex CLI binary is not available in this container", error_type="service_unavailable")
        sid = secrets.token_urlsafe(16)
        sess_home = Path(tempfile.mkdtemp(prefix=f"codex-login-{sid[:8]}-", dir=self.state_dir))
        sess = _DeviceAuthSession(sid, self.codex_bin, sess_home)
        with self._lock:
            self._prune_sessions()
            self._device_sessions[sid] = sess
        sess.start()
        with sess.lock:
            failed = sess.status == "failed"
            err = sess.error
            ver_url = sess.verification_url
            user_code = sess.user_code
            status = sess.status
        if failed:
            with self._lock:
                popped = self._device_sessions.pop(sid, None)
            if popped is not None:
                popped.close()
            raise HarnessHttpError(502, err or "failed to start device login")
        return {
            "session_id": sid,
            "status": status,
            "verification_url": ver_url,
            "user_code": user_code,
        }

    def poll_codex_device_auth(self, session_id: str) -> dict[str, Any]:
        if not _SAFE_SESSION_RE.fullmatch(session_id):
            raise HarnessHttpError(404, "unknown device auth session")
        with self._lock:
            self._prune_sessions()
            sess = self._device_sessions.get(session_id)
        if sess is None:
            raise HarnessHttpError(404, "device auth session not found or expired")
        with sess.lock:
            out: dict[str, Any] = {
                "session_id": session_id,
                "status": sess.status,
                "verification_url": sess.verification_url,
                "user_code": sess.user_code,
            }
            if sess.error:
                out["error"] = sess.error
            if sess.status == "complete" and sess.auth_bundle is not None:
                bundle = sess.auth_bundle
                sess.auth_bundle = None
                out["auth_bundle"] = {"method": "device_auth", "auth_json": bundle}
                self.set_credentials("codex", out["auth_bundle"])
                with self._lock:
                    popped = self._device_sessions.pop(session_id, None)
                if popped is not None:
                    popped.close()
        return out

    def chat_completion(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        raw_model = str(payload.get("model") or "").strip()
        matched = _MODEL_RE.fullmatch(raw_model)
        if matched is None:
            raise HarnessHttpError(400, f"model must start with claude/, codex/, or opencode/: {raw_model!r}")
        harness, model_name = matched.group(1), matched.group(2)
        system_text, user_text = _extract_messages(payload.get("messages"))
        schema = _extract_schema(payload.get("response_format"))

        with self._lock:
            cred = dict(self._creds.get(harness) or {})
        if not cred.get("method"):
            raise HarnessHttpError(401, f"{harness} harness is not authenticated", error_type="authentication_error")

        acquired = self._sem.acquire(timeout=min(30.0, self.request_timeout))
        if not acquired:
            raise HarnessHttpError(429, "AI harness is busy with concurrent requests", error_type="rate_limit_error")
        req_dir = Path(tempfile.mkdtemp(prefix=f"req-{harness}-", dir=self.state_dir))
        os.chmod(req_dir, 0o700)
        try:
            if harness == "claude":
                text, usage = self._invoke_claude(model_name, system_text, user_text, schema, cred, req_dir)
            elif harness == "codex":
                text, usage = self._invoke_codex(model_name, system_text, user_text, schema, cred, req_dir)
            else:
                text, usage = self._invoke_opencode(model_name, system_text, user_text, schema, cred, req_dir)
        finally:
            self._sem.release()
            shutil.rmtree(req_dir, ignore_errors=True)

        return {
            "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": raw_model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
            "usage": usage,
        }

    def _invoke_claude(
        self,
        model_name: str,
        system_text: str,
        user_text: str,
        schema: dict[str, Any] | None,
        cred: Mapping[str, Any],
        req_dir: Path,
    ) -> tuple[str, dict[str, int]]:
        env_extra = {
            "HOME": str(req_dir),
            "XDG_CONFIG_HOME": str(req_dir / ".config"),
            "DISABLE_AUTOUPDATER": "1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY": "1",
        }
        method = str(cred.get("method") or "")
        token = str(cred.get("token") or "")
        if not token:
            raise HarnessHttpError(401, "claude token is missing", error_type="authentication_error")
        if method == "oauth":
            env_extra["CLAUDE_CODE_OAUTH_TOKEN"] = token
        else:
            env_extra["ANTHROPIC_API_KEY"] = token

        empty_mcp = req_dir / "empty-mcp.json"
        empty_mcp.write_text('{"mcpServers":{}}', encoding="utf-8")
        argv = [
            self.claude_bin,
            "-p",
            "--model",
            model_name,
            "--output-format",
            "json",
            "--tools",
            "",
            "--strict-mcp-config",
            "--mcp-config",
            str(empty_mcp),
            "--no-session-persistence",
            "--disable-slash-commands",
        ]
        effective_system = system_text
        if schema is not None:
            schema_note = "Return only valid JSON matching this JSON Schema:\n" + json.dumps(schema, ensure_ascii=False)
            effective_system = f"{effective_system}\n\n{schema_note}".strip()
        if effective_system:
            argv.extend(["--append-system-prompt", effective_system])
        rc, stdout, stderr = self._runner(
            argv,
            env=_clean_base_env(env_extra),
            cwd=req_dir,
            stdin_text=user_text,
            timeout=self.request_timeout,
        )
        return _parse_claude_output(stdout, stderr, rc)

    def _invoke_codex(
        self,
        model_name: str,
        system_text: str,
        user_text: str,
        schema: dict[str, Any] | None,
        cred: Mapping[str, Any],
        req_dir: Path,
    ) -> tuple[str, dict[str, int]]:
        codex_home = req_dir / ".codex"
        codex_home.mkdir(parents=True, exist_ok=True)
        os.chmod(codex_home, 0o700)
        (codex_home / "config.toml").write_text(
            "check_for_update_on_startup = false\n"
            "disable_response_storage = true\n"
            "[analytics]\n"
            "enabled = false\n",
            encoding="utf-8",
        )
        env_extra = {
            "HOME": str(req_dir),
            "CODEX_HOME": str(codex_home),
        }
        method = str(cred.get("method") or "")
        if method == "api_key":
            api_key = str(cred.get("token") or cred.get("api_key") or "")
            if not api_key:
                raise HarnessHttpError(401, "codex API key is missing", error_type="authentication_error")
            env_extra["CODEX_API_KEY"] = api_key
        else:
            bundle = cred.get("auth_json")
            if not isinstance(bundle, Mapping):
                raise HarnessHttpError(401, "codex auth.json is missing", error_type="authentication_error")
            auth_path = codex_home / "auth.json"
            auth_path.write_text(json.dumps(bundle), encoding="utf-8")
            os.chmod(auth_path, 0o600)

        argv = [
            self.codex_bin,
            "exec",
            "--model",
            model_name,
            "--json",
            "--sandbox",
            "read-only",
            "--skip-git-repo-check",
            "--color",
            "never",
        ]
        if schema is not None:
            schema_file = req_dir / "output-schema.json"
            schema_file.write_text(json.dumps(schema), encoding="utf-8")
            argv.extend(["--output-schema", str(schema_file)])
        argv.append("-")

        prompt = f"{system_text}\n\n{user_text}".strip() if system_text else user_text
        rc, stdout, stderr = self._runner(
            argv,
            env=_clean_base_env(env_extra),
            cwd=req_dir,
            stdin_text=prompt,
            timeout=self.request_timeout,
        )
        return _parse_codex_output(stdout, stderr, rc)

    def _invoke_opencode(
        self,
        model_name: str,
        system_text: str,
        user_text: str,
        schema: dict[str, Any] | None,
        cred: Mapping[str, Any],
        req_dir: Path,
    ) -> tuple[str, dict[str, int]]:
        cfg_dir = req_dir / ".config" / "opencode"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (req_dir / ".local" / "share" / "opencode" / "log").mkdir(parents=True, exist_ok=True)
        (cfg_dir / "opencode.json").write_text(
            json.dumps({"permission": {"*": "deny"}, "plugin": [], "mcp": {}}),
            encoding="utf-8",
        )
        env_extra = {
            "HOME": str(req_dir),
            "XDG_CONFIG_HOME": str(req_dir / ".config"),
            "XDG_DATA_HOME": str(req_dir / ".local" / "share"),
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
        }
        mode = str(cred.get("mode") or "zen")
        api_key = str(cred.get("token") or cred.get("api_key") or "")
        if not api_key:
            raise HarnessHttpError(401, "opencode API key is missing", error_type="authentication_error")
        if mode == "go":
            env_extra["OPENCODE_GO_API_KEY"] = api_key
        else:
            env_extra["OPENCODE_API_KEY"] = api_key

        target_model = model_name if "/" in model_name else f"opencode/{model_name}"
        effective_system = system_text
        if schema is not None:
            schema_note = "Return only valid JSON matching this JSON Schema:\n" + json.dumps(schema, ensure_ascii=False)
            effective_system = f"{effective_system}\n\n{schema_note}".strip()
        prompt = f"{effective_system}\n\n{user_text}".strip() if effective_system else user_text
        argv = [
            self.opencode_bin,
            "run",
            "--format",
            "json",
            "--model",
            target_model,
        ]
        rc, stdout, stderr = self._runner(
            argv,
            env=_clean_base_env(env_extra),
            cwd=req_dir,
            stdin_text=prompt,
            timeout=self.request_timeout,
        )
        return _parse_opencode_output(stdout, stderr, rc)


class HarnessServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], state: HarnessState) -> None:
        self.state = state
        super().__init__(server_address, HarnessHandler)


class HarnessHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except OSError:
            pass
        self.close_connection = True

    def _send_error_json(self, error: HarnessHttpError) -> None:
        self._send_json(error.status, {"error": {"message": error.message, "type": error.error_type, "code": error.code}})

    def _read_json(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or not raw_len.isdigit():
            raise HarnessHttpError(411, "Content-Length required")
        length = int(raw_len)
        if length > MAX_BODY_BYTES:
            raise HarnessHttpError(413, "request body exceeds size limit")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise HarnessHttpError(400, "request body must be valid JSON") from None
        if not isinstance(data, dict):
            raise HarnessHttpError(400, "request body must be a JSON object")
        return data

    def _dispatch(self) -> None:
        state: HarnessState = self.server.state  # type: ignore[attr-defined]
        path = self.path.split("?", 1)[0]
        if path == "/health" and self.command == "GET":
            return self._send_json(200, {"status": "ok", "version": VERSION, "harnesses": list(HARNESSES)})

        if not state.check_bearer(self.headers.get("Authorization") or ""):
            return self._send_json(401, {"error": {"message": "unauthorized", "type": "authentication_error"}})

        try:
            if path == "/v1/models" and self.command == "GET":
                return self._send_json(200, state.models_payload())
            if path == "/v1/chat/completions" and self.command == "POST":
                body = self._read_json()
                return self._send_json(200, state.chat_completion(body))
            if path == "/auth/status" and self.command == "GET":
                return self._send_json(200, state.auth_status())
            if path == "/auth/claude/token" and self.command == "POST":
                body = self._read_json()
                token = str(body.get("token") or "").strip()
                if not token:
                    raise HarnessHttpError(400, "token is required")
                method = str(body.get("auth_type") or "").strip()
                if not method:
                    method = "oauth" if token.startswith("sk-ant-oat") else "api_key"
                return self._send_json(200, state.set_credentials("claude", {"method": method, "token": token}))
            if path == "/auth/codex/start" and self.command == "POST":
                return self._send_json(200, state.start_codex_device_auth())
            if path.startswith("/auth/codex/status/") and self.command == "GET":
                sid = path[len("/auth/codex/status/"):]
                return self._send_json(200, state.poll_codex_device_auth(sid))
            if path == "/auth/codex/token" and self.command == "POST":
                body = self._read_json()
                if "auth_json" in body:
                    raw_auth = body["auth_json"]
                    if isinstance(raw_auth, str):
                        try:
                            parsed = json.loads(raw_auth)
                        except json.JSONDecodeError:
                            raise HarnessHttpError(400, "auth_json must be valid JSON") from None
                    else:
                        parsed = raw_auth
                    if not isinstance(parsed, dict) or not parsed:
                        raise HarnessHttpError(400, "auth_json must be a non-empty JSON object")
                    return self._send_json(200, state.set_credentials("codex", {"method": "auth_json", "auth_json": parsed}))
                api_key = str(body.get("api_key") or body.get("token") or "").strip()
                if not api_key:
                    raise HarnessHttpError(400, "api_key or auth_json is required")
                return self._send_json(200, state.set_credentials("codex", {"method": "api_key", "token": api_key}))
            if path == "/auth/opencode/token" and self.command == "POST":
                body = self._read_json()
                api_key = str(body.get("api_key") or body.get("token") or "").strip()
                mode = str(body.get("mode") or "zen").strip().lower()
                if mode not in ("zen", "go", "api_key"):
                    raise HarnessHttpError(400, "mode must be zen, go, or api_key")
                if not api_key:
                    raise HarnessHttpError(400, "api_key is required")
                return self._send_json(200, state.set_credentials("opencode", {"method": mode, "mode": mode, "token": api_key}))
            if path.startswith("/auth/") and path.endswith("/sync") and self.command == "POST":
                harness = path[len("/auth/"):-len("/sync")]
                body = self._read_json()
                return self._send_json(200, state.set_credentials(harness, body))
            if path.startswith("/auth/") and self.command == "DELETE":
                harness = path[len("/auth/"):]
                state.clear_credentials(harness)
                return self._send_json(200, {"cleared": harness})
            raise HarnessHttpError(404, f"not found: {path}", error_type="not_found")
        except HarnessHttpError as error:
            return self._send_error_json(error)
        except Exception as error:
            logger.exception("Unhandled harness error")
            return self._send_error_json(HarnessHttpError(500, type(error).__name__, error_type="server_error"))

    do_GET = do_POST = do_DELETE = do_HEAD = _dispatch


def main() -> int:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "WARNING").upper(), format="%(levelname)s %(message)s")
    host = os.environ.get("HARNESS_HOST") or "0.0.0.0"
    port = int(os.environ.get("HARNESS_PORT") or "8195")
    state = HarnessState()
    server = HarnessServer((host, port), state)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
