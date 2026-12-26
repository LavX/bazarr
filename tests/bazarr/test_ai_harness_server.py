# coding=utf-8
"""Unit and HTTP contract tests for ``docker/ai-harness/server.py``."""

from __future__ import annotations

import http.client
import importlib.util
import json
import os
import socket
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


def _http_json(
    port: int, method: str, path: str, *, body: dict | None = None, bearer: str = ""
) -> tuple[int, dict]:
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
        return (
            0,
            json.dumps(
                {
                    "type": "result",
                    "is_error": False,
                    "result": "Translated line",
                    "usage": {"input_tokens": 11, "output_tokens": 7},
                }
            ),
            "",
        )

    state = SERVER_MOD.HarnessState(
        state_dir=tmp_path, claude_bin="/usr/local/bin/claude", runner=fake_runner
    )
    state.set_credentials(
        "claude", {"method": "oauth", "token": "sk-ant-oat01-example-secret-token"}
    )

    reply = state.chat_completion(
        {
            "model": "claude/sonnet",
            "messages": [
                {"role": "system", "content": "Translate subtitles."},
                {"role": "user", "content": "Hello world"},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "schema": {
                        "type": "object",
                        "properties": {"lines": {"type": "array"}},
                    }
                },
            },
        }
    )

    assert reply["choices"][0]["message"]["content"] == "Translated line"
    assert reply["usage"] == {
        "prompt_tokens": 11,
        "completion_tokens": 7,
        "total_tokens": 18,
    }

    argv = captured["argv"]
    assert argv[0] == "/usr/local/bin/claude"
    assert "-p" in argv
    assert "--bare" not in argv
    assert "--tools" in argv and argv[argv.index("--tools") + 1] == ""
    assert "--strict-mcp-config" in argv
    assert "--no-session-persistence" in argv
    assert "--disable-slash-commands" in argv
    assert "--append-system-prompt" in argv
    assert (
        "json_schema" in argv[argv.index("--append-system-prompt") + 1]
        or "JSON Schema" in argv[argv.index("--append-system-prompt") + 1]
    )
    assert json.loads(captured["mcp_json"]) == {"mcpServers": {}}
    assert (
        captured["env"]["CLAUDE_CODE_OAUTH_TOKEN"]
        == "sk-ant-oat01-example-secret-token"
    )
    assert "ANTHROPIC_API_KEY" not in captured["env"]
    assert captured["env"]["HOME"] == str(captured["cwd"])
    assert captured["stdin"] == "Hello world"
    assert not captured["cwd"].exists()

    state.set_credentials(
        "claude", {"method": "api_key", "token": "sk-ant-api03-example-key"}
    )
    state.chat_completion(
        {"model": "claude/haiku", "messages": [{"role": "user", "content": "Hi"}]}
    )
    assert captured["env"]["ANTHROPIC_API_KEY"] == "sk-ant-api03-example-key"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in captured["env"]


def test_claude_error_status_mapping(tmp_path):
    def fail_auth(argv, *, env, cwd, stdin_text, timeout):
        return 1, "", "Error: Not logged in or invalid token"

    state = SERVER_MOD.HarnessState(state_dir=tmp_path, runner=fail_auth)
    state.set_credentials("claude", {"method": "oauth", "token": "sk-ant-oat01-bad"})
    with pytest.raises(SERVER_MOD.HarnessHttpError) as exc_info:
        state.chat_completion(
            {"model": "claude/sonnet", "messages": [{"role": "user", "content": "x"}]}
        )
    assert exc_info.value.status == 401

    def fail_json(argv, *, env, cwd, stdin_text, timeout):
        return 0, json.dumps({"is_error": True, "result": "upstream failure"}), ""

    state2 = SERVER_MOD.HarnessState(state_dir=tmp_path, runner=fail_json)
    state2.set_credentials("claude", {"method": "api_key", "token": "sk-ant-api03-ok"})
    with pytest.raises(SERVER_MOD.HarnessHttpError) as exc2:
        state2.chat_completion(
            {"model": "claude/sonnet", "messages": [{"role": "user", "content": "x"}]}
        )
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
        captured["schema"] = json.loads(
            Path(argv[schema_flag + 1]).read_text(encoding="utf-8")
        )
        captured["config_toml"] = (cwd / ".codex" / "config.toml").read_text(
            encoding="utf-8"
        )
        out = "\n".join(
            [
                json.dumps({"type": "thread.started"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"type": "agent_message", "text": '{"ok": true}'},
                    }
                ),
                json.dumps(
                    {
                        "type": "turn.completed",
                        "usage": {"input_tokens": 20, "output_tokens": 5},
                    }
                ),
            ]
        )
        return 0, out, ""

    state = SERVER_MOD.HarnessState(
        state_dir=tmp_path, codex_bin="/usr/local/bin/codex", runner=fake_runner
    )
    state.set_credentials(
        "codex",
        {
            "method": "device_auth",
            "auth_json": {"tokens": {"access_token": "tok-123456"}},
        },
    )

    reply = state.chat_completion(
        {
            "model": "codex/gpt-5.4",
            "messages": [{"role": "user", "content": "Translate"}],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"schema": {"type": "object"}},
            },
        }
    )
    assert reply["choices"][0]["message"]["content"] == '{"ok": true}'
    assert reply["usage"] == {
        "prompt_tokens": 20,
        "completion_tokens": 5,
        "total_tokens": 25,
    }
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
    state.chat_completion(
        {
            "model": "codex/o4-mini",
            "messages": [{"role": "user", "content": "Hi"}],
            "response_format": {
                "type": "json_schema",
                "json_schema": {"schema": {"type": "object"}},
            },
        }
    )
    assert captured["env"]["CODEX_API_KEY"] == "sk-codex-12345678"
    assert "auth_json" not in captured


def test_opencode_invocation_permissions_and_log_dir(tmp_path):
    captured = {}

    def fake_runner(argv, *, env, cwd, stdin_text, timeout):
        captured["argv"] = list(argv)
        captured["env"] = dict(env)
        captured["stdin"] = stdin_text
        captured["opencode_json"] = json.loads(
            (cwd / ".config" / "opencode" / "opencode.json").read_text(encoding="utf-8")
        )
        captured["log_dir_exists"] = (
            cwd / ".local" / "share" / "opencode" / "log"
        ).is_dir()
        out = "\n".join(
            [
                json.dumps({"type": "text", "part": {"text": "Hallo "}}),
                json.dumps({"type": "text", "part": {"text": "Welt"}}),
                json.dumps(
                    {
                        "type": "step_finish",
                        "part": {"tokens": {"input": 9, "output": 4}},
                    }
                ),
            ]
        )
        return 0, out, ""

    state = SERVER_MOD.HarnessState(
        state_dir=tmp_path, opencode_bin="/usr/local/bin/opencode", runner=fake_runner
    )
    state.set_credentials(
        "opencode", {"method": "go", "mode": "go", "token": "oc-go-secret-key"}
    )

    reply = state.chat_completion(
        {
            "model": "opencode/big-pickle",
            "messages": [{"role": "user", "content": "- Hello?\n- Hello World!"}],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "schema": {
                        "type": "object",
                        "properties": {"lines": {"type": "array"}},
                    }
                },
            },
        }
    )
    assert reply["choices"][0]["message"]["content"] == "Hallo Welt"
    assert reply["usage"] == {
        "prompt_tokens": 9,
        "completion_tokens": 4,
        "total_tokens": 13,
    }
    assert captured["argv"] == [
        "/usr/local/bin/opencode",
        "run",
        "--standalone",
        "--format",
        "json",
        "--model",
        "opencode/big-pickle",
    ]
    assert captured["stdin"].startswith(
        "Return only valid JSON matching this JSON Schema:"
    )
    assert "- Hello?\n- Hello World!" in captured["stdin"]
    assert captured["opencode_json"] == {
        "permission": {"*": "deny"},
        "plugin": [],
        "mcp": {},
    }
    assert captured["log_dir_exists"] is True
    assert captured["env"]["OPENCODE_DISABLE_AUTOUPDATE"] == "1"
    assert captured["env"]["OPENCODE_GO_API_KEY"] == "oc-go-secret-key"


def test_subprocess_timeout_kills_process_group_and_returns_504(tmp_path):
    slow_bin = _write_exec(
        tmp_path / "slow-cli",
        "import time\ntime.sleep(30)\n",
    )
    state = SERVER_MOD.HarnessState(
        state_dir=tmp_path, opencode_bin=slow_bin, request_timeout=0.3
    )
    state.set_credentials(
        "opencode", {"method": "zen", "mode": "zen", "token": "oc-zen-key"}
    )

    started = time.monotonic()
    with pytest.raises(SERVER_MOD.HarnessHttpError) as exc_info:
        state.chat_completion(
            {
                "model": "opencode/big-pickle",
                "messages": [{"role": "user", "content": "test"}],
            }
        )
    assert exc_info.value.status == 504
    assert time.monotonic() - started < 6.0


def test_concurrency_semaphore_returns_429(tmp_path):
    entered = threading.Event()
    release = threading.Event()

    def blocking_runner(argv, *, env, cwd, stdin_text, timeout):
        entered.set()
        release.wait(timeout=5.0)
        return (
            0,
            json.dumps(
                {"result": "ok", "usage": {"input_tokens": 1, "output_tokens": 1}}
            ),
            "",
        )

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
        target=lambda: results.append(
            state.chat_completion(
                {
                    "model": "claude/sonnet",
                    "messages": [{"role": "user", "content": "a"}],
                }
            )
        ),
        daemon=True,
    )
    t.start()
    assert entered.wait(timeout=2.0)

    with pytest.raises(SERVER_MOD.HarnessHttpError) as exc_info:
        state.chat_completion(
            {"model": "claude/sonnet", "messages": [{"role": "user", "content": "b"}]}
        )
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
    assert completed["auth_bundle"] == {
        "method": "device_auth",
        "auth_json": {"tokens": {"refresh_token": "rt-secret"}},
    }
    assert state.auth_status()["harnesses"]["codex"]["authenticated"] is True

    # Session is removed once completed and returned.
    with pytest.raises(SERVER_MOD.HarnessHttpError) as exc_info:
        state.poll_codex_device_auth(sid)
    assert exc_info.value.status == 404

    # Synchronous device-auth failure cleans up session directory and map immediately.
    bad_codex = _write_exec(
        tmp_path / "codex-fail", "import sys; print('boom'); sys.exit(2)\n"
    )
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
        assert body == {
            "authenticated": True,
            "method": "oauth",
            "binary_available": True,
        }

        status, models = _http_json(
            port, "GET", "/v1/models", bearer="bearer-secret-12345"
        )
        assert status == 200
        claude_models = [item for item in models["data"] if item["harness"] == "claude"]
        assert claude_models and all(
            item["authenticated"] is True for item in claude_models
        )

        status, cleared = _http_json(
            port, "DELETE", "/auth/claude", bearer="bearer-secret-12345"
        )
        assert status == 200 and cleared == {"cleared": "claude"}
        status, auth_after = _http_json(
            port, "GET", "/auth/status", bearer="bearer-secret-12345"
        )
        assert auth_after["harnesses"]["claude"]["authenticated"] is False
        assert auth_after["harnesses"]["codex"]["binary_available"] is False
    finally:
        server.shutdown()
        server.server_close()


def test_opencode_device_auth_free_mode_and_subpath_model(tmp_path):
    flag_file = tmp_path / "oc.flag"
    opencode_stub = _write_exec(
        tmp_path / "opencode",
        f"""
import json, pathlib, sys, time
if sys.argv[1:6] == ["auth", "login", "--standalone", "opencode", "--method"] and sys.argv[6] == "device":
    print("Enter code: RNQD-QMWK", flush=True)
    print("https://opencode.ai/console/device?user_code=RNQD-QMWK&client_id=opencode-cli", flush=True)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not pathlib.Path({str(flag_file)!r}).exists():
        time.sleep(0.05)
    sys.exit(0)
if sys.argv[1:3] == ["auth", "export"]:
    print(json.dumps([{{"id": "opencode", "key": "oc-device-key"}}]))
    sys.exit(0)
sys.exit(1)
""",
    )
    state = SERVER_MOD.HarnessState(
        state_dir=tmp_path / "state", opencode_bin=opencode_stub
    )
    started = state.start_interactive_auth("opencode")
    sid = started["session_id"]
    assert started["user_code"] == "RNQD-QMWK"
    assert "opencode.ai/console/device" in (started["verification_url"] or "")

    flag_file.write_text("ok", encoding="utf-8")
    completed = None
    for _ in range(40):
        poll = state.poll_interactive_auth("opencode", sid)
        if poll["status"] == "complete":
            completed = poll
            break
        time.sleep(0.05)
    assert completed is not None
    assert completed["auth_bundle"] == {
        "method": "device_auth",
        "auth_export": [{"id": "opencode", "key": "oc-device-key"}],
    }

    # Verify _invoke_opencode imports auth_export and supports free mode + provider subpath models.
    calls = []

    def fake_runner(argv, *, env, cwd, stdin_text, timeout):
        calls.append((list(argv), stdin_text))
        if argv[1:3] == ["auth", "import"]:
            return 0, "", ""
        return 0, json.dumps({"type": "text", "part": {"text": "done"}}), ""

    state2 = SERVER_MOD.HarnessState(
        state_dir=tmp_path / "s2",
        opencode_bin="/usr/local/bin/opencode",
        runner=fake_runner,
    )
    state2.set_credentials("opencode", completed["auth_bundle"])
    res = state2.chat_completion(
        {
            "model": "opencode/opencode-go/minimax-m2.7",
            "messages": [{"role": "user", "content": "hi"}],
        }
    )
    assert res["choices"][0]["message"]["content"] == "done"
    assert calls[0][0] == ["/usr/local/bin/opencode", "auth", "import", "--standalone"]
    assert calls[1][0] == [
        "/usr/local/bin/opencode",
        "run",
        "--standalone",
        "--format",
        "json",
        "--model",
        "opencode-go/minimax-m2.7",
    ]

    calls.clear()
    state2.set_credentials("opencode", {"method": "free", "mode": "free"})
    res2 = state2.chat_completion(
        {
            "model": "opencode/big-pickle",
            "messages": [{"role": "user", "content": "hi"}],
        }
    )
    assert res2["choices"][0]["message"]["content"] == "done"
    assert len(calls) == 1


def test_claude_interactive_oauth_code_and_credentials_file(tmp_path):
    url = (
        "https://claude.com/cai/oauth/authorize?code=true"
        "&client_id=9d1c250a-e61b-44d9-88ed-5944d1962f5e"
        "&response_type=code&state=test123"
    )
    claude_stub = _write_exec(
        tmp_path / "claude",
        f"""
import json, os, pathlib, sys
if sys.argv[1:3] == ["auth", "login"]:
    assert os.environ.get("CLAUDE_CODE_FULL_SIGN_IN_LINK") == "1"
    print("Opening browser to sign in...", flush=True)
    print("If the browser didn't open, visit:", flush=True)
    print(f"\\x1b]8;;{url}\\x07{url}\\x1b]8;;\\x07", flush=True)
    print("Paste code here if prompted > ", end="", flush=True)
    code = sys.stdin.readline().strip()
    if code == "good-code#state":
        cdir = pathlib.Path(os.environ["CLAUDE_CONFIG_DIR"])
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / ".credentials.json").write_text(json.dumps({{"claudeAiOauth": {{"accessToken": "acc-12345678"}}}}), encoding="utf-8")
        sys.exit(0)
    print("Couldn't log in: That code wasn't accepted.", flush=True)
    sys.exit(1)
sys.exit(1)
""",
    )
    state = SERVER_MOD.HarnessState(
        state_dir=tmp_path / "state", claude_bin=claude_stub
    )
    started = state.start_interactive_auth("claude")
    assert started["needs_code"] is True
    assert started["status"] == "awaiting_code"
    assert started["verification_url"] == url

    done = state.submit_interactive_code(
        "claude", started["session_id"], "good-code#state"
    )
    assert done["status"] == "complete"
    assert done["auth_bundle"]["method"] == "claude_oauth"
    assert (
        done["auth_bundle"]["credentials_json"]["claudeAiOauth"]["accessToken"]
        == "acc-12345678"
    )

    # Bad code surfaces the real error line rather than the opening banner.
    bad_start = state.start_interactive_auth("claude")
    bad_done = state.submit_interactive_code(
        "claude", bad_start["session_id"], "wrong-code"
    )
    assert bad_done["status"] == "failed"
    assert "wasn't accepted" in (bad_done["error"] or "")

    captured = {}

    def fake_runner(argv, *, env, cwd, stdin_text, timeout):
        cpath = Path(env["CLAUDE_CONFIG_DIR"]) / ".credentials.json"
        captured["mode"] = stat.S_IMODE(cpath.stat().st_mode)
        captured["creds"] = json.loads(cpath.read_text(encoding="utf-8"))
        return (
            0,
            json.dumps(
                {
                    "result": "translated",
                    "usage": {"input_tokens": 2, "output_tokens": 2},
                }
            ),
            "",
        )

    state2 = SERVER_MOD.HarnessState(
        state_dir=tmp_path / "s2",
        claude_bin="/usr/local/bin/claude",
        runner=fake_runner,
    )
    state2.set_credentials("claude", done["auth_bundle"])
    reply = state2.chat_completion(
        {
            "model": "claude/claude-sonnet-5",
            "messages": [{"role": "user", "content": "hi"}],
        }
    )
    assert reply["choices"][0]["message"]["content"] == "translated"
    assert captured["mode"] == 0o600
    assert captured["creds"]["claudeAiOauth"]["accessToken"] == "acc-12345678"


def test_error_status_mapping_surfaces_quota_rate_limit_and_model_errors():
    assert SERVER_MOD._error_status_for_detail("Unauthorized: invalid token") == 401
    assert (
        SERVER_MOD._error_status_for_detail(
            "Free usage limit reached. Subscribe to OpenCode Go."
        )
        == 402
    )
    assert (
        SERVER_MOD._error_status_for_detail("Rate limit exceeded, try again later")
        == 429
    )
    assert SERVER_MOD._error_status_for_detail("Model not found: unknown-model") == 400
    assert (
        SERVER_MOD._error_status_for_detail(
            "Model unavailable: opencode-go/minimax-m2.7"
        )
        == 400
    )
    assert SERVER_MOD._error_status_for_detail("unexpected process crash") == 502


def test_list_opencode_models_imports_device_auth_and_maps_ids(tmp_path):
    calls = []

    def fake_runner(argv, *, env, cwd, stdin_text, timeout):
        calls.append(list(argv))
        if argv[1:4] == ["auth", "import", "--standalone"]:
            return 0, "", ""
        if argv[1:3] == ["models", "--standalone"]:
            return 0, "opencode-go/claude-haiku-5-5\nopencode/big-pickle\n", ""
        return 1, "", "unexpected"

    state = SERVER_MOD.HarnessState(
        state_dir=tmp_path, opencode_bin="/usr/local/bin/opencode", runner=fake_runner
    )
    state.set_credentials(
        "opencode",
        {"method": "device_auth", "auth_export": [{"id": "opencode", "value": {}}]},
    )
    res = state.list_opencode_models()
    assert calls == [
        ["/usr/local/bin/opencode", "auth", "import", "--standalone"],
        ["/usr/local/bin/opencode", "models", "--standalone"],
    ]
    assert res["models"] == [
        {
            "id": "opencode/opencode-go/claude-haiku-5-5",
            "raw_id": "opencode-go/claude-haiku-5-5",
            "provider": "opencode-go",
            "model": "claude-haiku-5-5",
        },
        {
            "id": "opencode/big-pickle",
            "raw_id": "opencode/big-pickle",
            "provider": "opencode",
            "model": "big-pickle",
        },
    ]


def _wait_pid_dead(pid: int, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        stat_path = Path(f"/proc/{pid}/stat")
        if stat_path.exists():
            try:
                raw = stat_path.read_text(encoding="utf-8", errors="ignore")
                rparen = raw.rfind(")")
                if rparen != -1 and raw[rparen + 2 : rparen + 3] == "Z":
                    return True
            except OSError:
                return True
        time.sleep(0.05)
    return False


def test_run_subprocess_kills_process_tree_on_cancel_event(tmp_path):
    pids_file = tmp_path / "pids.json"
    script = f"""
import json, os, pathlib, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
pathlib.Path({str(pids_file)!r}).write_text(json.dumps([os.getpid(), child.pid]), encoding="utf-8")
time.sleep(30)
"""
    cancel_event = threading.Event()
    started = time.monotonic()
    exc_holder = []

    def _run():
        try:
            SERVER_MOD._run_subprocess(
                [os.sys.executable, "-c", script],
                env=os.environ.copy(),
                cwd=tmp_path,
                stdin_text="",
                timeout=30.0,
                cancel_event=cancel_event,
            )
        except SERVER_MOD.HarnessHttpError as exc:
            exc_holder.append(exc)

    t = threading.Thread(target=_run, daemon=True)
    t.start()

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and not pids_file.exists():
        time.sleep(0.02)
    assert pids_file.exists()
    parent_pid, child_pid = json.loads(pids_file.read_text(encoding="utf-8"))

    cancel_event.set()
    t.join(timeout=2.5)
    assert not t.is_alive()
    assert time.monotonic() - started < 2.5
    assert len(exc_holder) == 1
    assert exc_holder[0].status == 499
    assert _wait_pid_dead(parent_pid)
    assert _wait_pid_dead(child_pid)


def test_chat_completion_cancels_subprocess_on_client_disconnect(tmp_path):
    pid_file = tmp_path / "opencode.pid"
    mode_file = tmp_path / "mode.txt"
    mode_file.write_text("hang", encoding="utf-8")
    opencode_stub = _write_exec(
        tmp_path / "opencode",
        f"""
import json, os, pathlib, sys, time
pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
mode = pathlib.Path({str(mode_file)!r}).read_text(encoding="utf-8").strip()
if mode == "hang":
    time.sleep(30)
print(json.dumps({{"type": "text", "part": {{"text": "fast-ok"}}}}))
""",
    )
    state_dir = tmp_path / "state"
    state = SERVER_MOD.HarnessState(
        state_dir=state_dir,
        opencode_bin=opencode_stub,
        max_concurrent=1,
        request_timeout=30.0,
        bearer_token="tok-secret",
    )
    state.set_credentials("opencode", {"method": "free", "mode": "free"})
    server = SERVER_MOD.HarnessServer(("127.0.0.1", 0), state)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    try:
        body = json.dumps(
            {
                "model": "opencode/big-pickle",
                "messages": [{"role": "user", "content": "hi"}],
            }
        ).encode("utf-8")
        req = (
            b"POST /v1/chat/completions HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Authorization: Bearer tok-secret\r\n"
            b"Content-Type: application/json\r\n"
            + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode(
                "ascii"
            )
            + body
        )
        sock = socket.create_connection(("127.0.0.1", port), timeout=5.0)
        sock.sendall(req)

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not pid_file.exists():
            time.sleep(0.02)
        assert pid_file.exists()
        hung_pid = int(pid_file.read_text(encoding="utf-8").strip())

        t_close = time.monotonic()
        sock.close()
        assert _wait_pid_dead(hung_pid, timeout=2.5)
        assert time.monotonic() - t_close < 2.5

        req_dirs_deadline = time.monotonic() + 2.0
        while time.monotonic() < req_dirs_deadline and list(
            state_dir.glob("req-opencode-*")
        ):
            time.sleep(0.05)
        assert list(state_dir.glob("req-opencode-*")) == []

        mode_file.write_text("fast", encoding="utf-8")
        status, reply = _http_json(
            port,
            "POST",
            "/v1/chat/completions",
            body={
                "model": "opencode/big-pickle",
                "messages": [{"role": "user", "content": "hi"}],
            },
            bearer="tok-secret",
        )
        assert status == 200
        assert reply["choices"][0]["message"]["content"] == "fast-ok"
    finally:
        server.shutdown()
        server.server_close()


def test_resolve_bind_host_defaults_safely_and_honors_explicit_override(caplog):
    import logging

    assert SERVER_MOD._resolve_bind_host({}) == "127.0.0.1"
    assert SERVER_MOD._resolve_bind_host({"HARNESS_BEARER_TOKEN": "tok"}) == "0.0.0.0"

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="bazarr_ai_harness"):
        assert (
            SERVER_MOD._resolve_bind_host({"HARNESS_HOST": "127.0.0.1"}) == "127.0.0.1"
        )
    assert caplog.records == []

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="bazarr_ai_harness"):
        assert SERVER_MOD._resolve_bind_host({"HARNESS_HOST": "0.0.0.0"}) == "0.0.0.0"
    assert any(
        r.levelno == logging.WARNING and "HARNESS_BEARER_TOKEN" in r.getMessage()
        for r in caplog.records
    )
