# coding=utf-8
"""Unit and HTTP contract tests for ``docker/ai-harness/server.py``."""
from __future__ import annotations

import http.client
import importlib.util
import json
import os
import stat
import sys
import threading
import time
from pathlib import Path

import pytest


def _load_server_module():
    path = Path(__file__).resolve().parents[2] / "docker" / "ai-harness" / "server.py"
    spec = importlib.util.spec_from_file_location("ai_harness_server", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


SERVER_MOD = _load_server_module()


def _write_exec(path: Path, body: str) -> str:
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    os.chmod(path, stat.S_IRWXU)
    return str(path)


def _http_json(port: int, method: str, path: str, *, body: dict | None = None, bearer: str = "") -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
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
        data = resp.read()
        return resp.status, json.loads(data.decode("utf-8"))
    finally:
        conn.close()


def test_claude_invocation_flags_oauth_vs_api_key_and_no_bare(tmp_path):
    captured = {}

    def fake_runner(argv, *, env, cwd, stdin_text, timeout):
        captured["argv"] = list(argv)
        captured["env"] = dict(env)
        captured["cwd"] = cwd
        captured["stdin"] = stdin_text
        captured["mcp_json"] = (cwd / "empty-mcp.json").read_text(encoding="utf-8")
        return 0, json.dumps({
            "type": "result",
            "is_error": False,
            "result": "Translated line",
            "usage": {"input_tokens": 11, "output_tokens": 7},
        }), ""

    state = SERVER_MOD.HarnessState(state_dir=tmp_path, claude_bin="/usr/local/bin/claude", runner=fake_runner)
    state.set_credentials("claude", {"method": "oauth", "token": "sk-ant-oat01-example-secret-token"})

    reply = state.chat_completion({
        "model": "claude/sonnet",
        "messages": [
            {"role": "system", "content": "Translate subtitles."},
            {"role": "user", "content": "Hello world"},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"schema": {"type": "object", "properties": {"lines": {"type": "array"}}}},
        },
    })

    assert reply["choices"][0]["message"]["content"] == "Translated line"
    assert reply["usage"] == {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}

    argv = captured["argv"]
    assert argv[0] == "/usr/local/bin/claude"
    assert "-p" in argv
    assert "--bare" not in argv
    assert "--tools" in argv and argv[argv.index("--tools") + 1] == ""
    assert "--strict-mcp-config" in argv
    assert "--no-session-persistence" in argv
    assert "--disable-slash-commands" in argv
    assert "--append-system-prompt" in argv
    assert "json_schema" in argv[argv.index("--append-system-prompt") + 1] or "JSON Schema" in argv[argv.index("--append-system-prompt") + 1]
    assert json.loads(captured["mcp_json"]) == {"mcpServers": {}}
    assert captured["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-example-secret-token"
    assert "ANTHROPIC_API_KEY" not in captured["env"]
    assert captured["env"]["HOME"] == str(captured["cwd"])
    assert captured["stdin"] == "Hello world"
    assert not captured["cwd"].exists()

    state.set_credentials("claude", {"method": "api_key", "token": "sk-ant-api03-example-key"})
    state.chat_completion({"model": "claude/haiku", "messages": [{"role": "user", "content": "Hi"}]})
    assert captured["env"]["ANTHROPIC_API_KEY"] == "sk-ant-api03-example-key"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in captured["env"]


def test_claude_error_status_mapping(tmp_path):
    def fail_auth(argv, *, env, cwd, stdin_text, timeout):
        return 1, "", "Error: Not logged in or invalid token"

    state = SERVER_MOD.HarnessState(state_dir=tmp_path, runner=fail_auth)
    state.set_credentials("claude", {"method": "oauth", "token": "sk-ant-oat01-bad"})
    with pytest.raises(SERVER_MOD.HarnessHttpError) as exc_info:
        state.chat_completion({"model": "claude/sonnet", "messages": [{"role": "user", "content": "x"}]})
    assert exc_info.value.status == 401

    def fail_json(argv, *, env, cwd, stdin_text, timeout):
        return 0, json.dumps({"is_error": True, "result": "upstream failure"}), ""

    state2 = SERVER_MOD.HarnessState(state_dir=tmp_path, runner=fail_json)
    state2.set_credentials("claude", {"method": "api_key", "token": "sk-ant-api03-ok"})
    with pytest.raises(SERVER_MOD.HarnessHttpError) as exc2:
        state2.chat_completion({"model": "claude/sonnet", "messages": [{"role": "user", "content": "x"}]})
    assert exc2.value.status == 502


def test_codex_invocation_modes_and_auth_json_permissions(tmp_path):
    captured = {}

    def fake_runner(argv, *, env, cwd, stdin_text, timeout):
        captured["argv"] = list(argv)
        captured["env"] = dict(env)
        captured["stdin"] = stdin_text
        auth_file = cwd / ".codex" / "auth.json"
        if auth_file.is_file():
            captured["auth_mode"] = stat.S_IMODE(auth_file.stat().st_mode)
            captured["auth_json"] = json.loads(auth_file.read_text(encoding="utf-8"))
        schema_flag = argv.index("--output-schema")
        captured["schema"] = json.loads(Path(argv[schema_flag + 1]).read_text(encoding="utf-8"))
        captured["config_toml"] = (cwd / ".codex" / "config.toml").read_text(encoding="utf-8")
        out = "\n".join([
            json.dumps({"type": "thread.started"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": '{"ok": true}'}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": 5}}),
        ])
        return 0, out, ""

    state = SERVER_MOD.HarnessState(state_dir=tmp_path, codex_bin="/usr/local/bin/codex", runner=fake_runner)
    state.set_credentials("codex", {"method": "device_auth", "auth_json": {"tokens": {"access_token": "tok-123456"}}})

    reply = state.chat_completion({
        "model": "codex/gpt-5.4",
        "messages": [{"role": "user", "content": "Translate"}],
        "response_format": {"type": "json_schema", "json_schema": {"schema": {"type": "object"}}},
    })
    assert reply["choices"][0]["message"]["content"] == '{"ok": true}'
    assert reply["usage"] == {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25}
    argv = captured["argv"]
    assert argv[:2] == ["/usr/local/bin/codex", "exec"]
    assert "--sandbox" in argv and argv[argv.index("--sandbox") + 1] == "read-only"
    assert "--skip-git-repo-check" in argv
    assert captured["auth_mode"] == 0o600
    assert captured["auth_json"]["tokens"]["access_token"] == "tok-123456"
    assert "disable_response_storage = true" in captured["config_toml"]
    assert captured["schema"] == {"type": "object"}

    captured.clear()
    state.set_credentials("codex", {"method": "api_key", "token": "sk-codex-12345678"})
    state.chat_completion({
        "model": "codex/o4-mini",
        "messages": [{"role": "user", "content": "Hi"}],
        "response_format": {"type": "json_schema", "json_schema": {"schema": {"type": "object"}}},
    })
    assert captured["env"]["CODEX_API_KEY"] == "sk-codex-12345678"
    assert "auth_json" not in captured


def test_opencode_invocation_permissions_and_log_dir(tmp_path):
    captured = {}

    def fake_runner(argv, *, env, cwd, stdin_text, timeout):
        captured["argv"] = list(argv)
        captured["env"] = dict(env)
        captured["stdin"] = stdin_text
        captured["opencode_json"] = json.loads((cwd / ".config" / "opencode" / "opencode.json").read_text(encoding="utf-8"))
        captured["log_dir_exists"] = (cwd / ".local" / "share" / "opencode" / "log").is_dir()
        out = "\n".join([
            json.dumps({"type": "text", "part": {"text": "Hallo "}}),
            json.dumps({"type": "text", "part": {"text": "Welt"}}),
            json.dumps({"type": "step_finish", "part": {"tokens": {"input": 9, "output": 4}}}),
        ])
        return 0, out, ""

    state = SERVER_MOD.HarnessState(state_dir=tmp_path, opencode_bin="/usr/local/bin/opencode", runner=fake_runner)
    state.set_credentials("opencode", {"method": "go", "mode": "go", "token": "oc-go-secret-key"})

    reply = state.chat_completion({
        "model": "opencode/big-pickle",
        "messages": [{"role": "user", "content": "- Hello?\n- Hello World!"}],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"schema": {"type": "object", "properties": {"lines": {"type": "array"}}}},
        },
    })
    assert reply["choices"][0]["message"]["content"] == "Hallo Welt"
    assert reply["usage"] == {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13}
    assert captured["argv"] == ["/usr/local/bin/opencode", "run", "--format", "json", "--model", "opencode/big-pickle"]
    assert captured["stdin"].startswith("Return only valid JSON matching this JSON Schema:")
    assert "- Hello?\n- Hello World!" in captured["stdin"]
    assert captured["opencode_json"] == {"permission": {"*": "deny"}, "plugin": [], "mcp": {}}
    assert captured["log_dir_exists"] is True
    assert captured["env"]["OPENCODE_DISABLE_AUTOUPDATE"] == "1"
    assert captured["env"]["OPENCODE_GO_API_KEY"] == "oc-go-secret-key"


def test_subprocess_timeout_kills_process_group_and_returns_504(tmp_path):
    slow_bin = _write_exec(
        tmp_path / "slow-cli",
        "import time\ntime.sleep(30)\n",
    )
    state = SERVER_MOD.HarnessState(state_dir=tmp_path, opencode_bin=slow_bin, request_timeout=0.3)
    state.set_credentials("opencode", {"method": "zen", "mode": "zen", "token": "oc-zen-key"})

    started = time.monotonic()
    with pytest.raises(SERVER_MOD.HarnessHttpError) as exc_info:
        state.chat_completion({"model": "opencode/big-pickle", "messages": [{"role": "user", "content": "test"}]})
    assert exc_info.value.status == 504
    assert time.monotonic() - started < 6.0


def test_concurrency_semaphore_returns_429(tmp_path):
    entered = threading.Event()
    release = threading.Event()

    def blocking_runner(argv, *, env, cwd, stdin_text, timeout):
        entered.set()
        release.wait(timeout=5.0)
        return 0, json.dumps({"result": "ok", "usage": {"input_tokens": 1, "output_tokens": 1}}), ""

    state = SERVER_MOD.HarnessState(
        state_dir=tmp_path,
        claude_bin="/usr/local/bin/claude",
        max_concurrent=1,
        request_timeout=0.15,
        runner=blocking_runner,
    )
    state.set_credentials("claude", {"method": "api_key", "token": "sk-ant-api03-key"})

    results = []
    t = threading.Thread(
        target=lambda: results.append(state.chat_completion({"model": "claude/sonnet", "messages": [{"role": "user", "content": "a"}]})),
        daemon=True,
    )
    t.start()
    assert entered.wait(timeout=2.0)

    with pytest.raises(SERVER_MOD.HarnessHttpError) as exc_info:
        state.chat_completion({"model": "claude/sonnet", "messages": [{"role": "user", "content": "b"}]})
    assert exc_info.value.status == 429

    release.set()
    t.join(timeout=3.0)
    assert len(results) == 1


def test_codex_device_auth_flow_and_one_shot_bundle(tmp_path):
    flag_file = tmp_path / "finish.flag"
    codex_stub = _write_exec(
        tmp_path / "codex",
        f"""
import json, os, pathlib, sys, time
if sys.argv[1:3] == ["login", "--device-auth"]:
    print("\\x1b[36mVisit https://auth.openai.com/codex/device and enter code ABCD-1234\\x1b[0m", flush=True)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not pathlib.Path({str(flag_file)!r}).exists():
        time.sleep(0.05)
    codex_dir = pathlib.Path(os.environ["CODEX_HOME"])
    codex_dir.mkdir(parents=True, exist_ok=True)
    (codex_dir / "auth.json").write_text(json.dumps({{"tokens": {{"refresh_token": "rt-secret"}}}}), encoding="utf-8")
    sys.exit(0)
sys.exit(1)
""",
    )
    state = SERVER_MOD.HarnessState(state_dir=tmp_path / "state", codex_bin=codex_stub)
    started = state.start_codex_device_auth()
    sid = started["session_id"]
    assert started["status"] == "pending"
    assert started["verification_url"] == "https://auth.openai.com/codex/device"
    assert started["user_code"] == "ABCD-1234"

    pending = state.poll_codex_device_auth(sid)
    assert pending["status"] == "pending"
    assert "auth_bundle" not in pending

    flag_file.write_text("done", encoding="utf-8")
    completed = None
    for _ in range(40):
        poll = state.poll_codex_device_auth(sid)
        if poll["status"] == "complete":
            completed = poll
            break
        time.sleep(0.05)
    assert completed is not None
    assert completed["auth_bundle"] == {"method": "device_auth", "auth_json": {"tokens": {"refresh_token": "rt-secret"}}}
    assert state.auth_status()["harnesses"]["codex"]["authenticated"] is True

    # Session is removed once completed and returned.
    with pytest.raises(SERVER_MOD.HarnessHttpError) as exc_info:
        state.poll_codex_device_auth(sid)
    assert exc_info.value.status == 404

    # Synchronous device-auth failure cleans up session directory and map immediately.
    bad_codex = _write_exec(tmp_path / "codex-fail", "import sys; print('boom'); sys.exit(2)\n")
    state_dir2 = tmp_path / "state-fail"
    state2 = SERVER_MOD.HarnessState(state_dir=state_dir2, codex_bin=bad_codex)
    with pytest.raises(SERVER_MOD.HarnessHttpError) as exc2:
        state2.start_codex_device_auth()
    assert exc2.value.status == 502
    assert list(state_dir2.glob("codex-login-*")) == []


def test_http_server_bearer_auth_models_and_delete(tmp_path):
    claude_bin = _write_exec(tmp_path / "claude", "print('{}')\n")
    state = SERVER_MOD.HarnessState(
        state_dir=tmp_path / "state",
        claude_bin=claude_bin,
        codex_bin="/nonexistent/codex",
        opencode_bin="/nonexistent/opencode",
        bearer_token="bearer-secret-12345",
    )
    server = SERVER_MOD.HarnessServer(("127.0.0.1", 0), state)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        status, health = _http_json(port, "GET", "/health")
        assert status == 200 and health["status"] == "ok"

        status, _ = _http_json(port, "GET", "/auth/status")
        assert status == 401
        status, _ = _http_json(port, "GET", "/auth/status", bearer="wrong")
        assert status == 401

        status, err_json = _http_json(
            port,
            "POST",
            "/auth/codex/token",
            body={"auth_json": "{not-valid-json"},
            bearer="bearer-secret-12345",
        )
        assert status == 400 and "valid JSON" in err_json["error"]["message"]

        status, body = _http_json(
            port,
            "POST",
            "/auth/claude/token",
            body={"token": "sk-ant-oat01-user-oauth"},
            bearer="bearer-secret-12345",
        )
        assert status == 200
        assert body == {"authenticated": True, "method": "oauth", "binary_available": True}

        status, models = _http_json(port, "GET", "/v1/models", bearer="bearer-secret-12345")
        assert status == 200
        claude_models = [item for item in models["data"] if item["harness"] == "claude"]
        assert claude_models and all(item["authenticated"] is True for item in claude_models)

        status, cleared = _http_json(port, "DELETE", "/auth/claude", bearer="bearer-secret-12345")
        assert status == 200 and cleared == {"cleared": "claude"}
        status, auth_after = _http_json(port, "GET", "/auth/status", bearer="bearer-secret-12345")
        assert auth_after["harnesses"]["claude"]["authenticated"] is False
        assert auth_after["harnesses"]["codex"]["binary_available"] is False
    finally:
        server.shutdown()
        server.server_close()
