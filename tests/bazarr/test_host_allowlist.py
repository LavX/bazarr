"""
Tests for the request-host check and its approval code.

While no login mode is configured, Bazarr+ answers every request that reaches
it, whatever hostname it arrived for. This suite pins the gate that refuses
hostnames the install does not recognize, the default set of hostnames that are
always answered, the way an operator allows one more, and the same check in the
Docker supervisor, which is the only layer that sees the client-facing hostname
when general.trusted_proxy names an outer proxy.

The middleware tests run against the real application factory wherever the
answer depends on the wiring: a stub app cannot produce the settings shell or
the Socket.IO transport, so its body assertions say nothing about them.
"""

import asyncio
import http.client
import importlib.util
import json
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from aiohttp import ClientTimeout, TCPConnector, web
from aiohttp.test_utils import TestClient, TestServer
from flask import Flask


SUPERVISOR_PATH = Path(__file__).resolve().parents[2] / "docker" / "supervisor.py"
_SUPERVISOR_SPEC = importlib.util.spec_from_file_location(
    "bazarr_docker_supervisor_host", SUPERVISOR_PATH
)
supervisor = importlib.util.module_from_spec(_SUPERVISOR_SPEC)
_SUPERVISOR_SPEC.loader.exec_module(supervisor)

API_KEY = "testapikeytestapikeytestapikey12"

FOREIGN_HOST = "attacker.example.com"
FOREIGN_HOST_HEADER = "attacker.example.com:6767"


def _config(auth_type=None, allowed_hosts=None, base_url=""):
    return SimpleNamespace(
        auth=SimpleNamespace(type=auth_type, apikey=API_KEY),
        general=SimpleNamespace(
            base_url=base_url, allowed_hosts=list(allowed_hosts or [])
        ),
    )


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


@pytest.fixture
def console_log():
    """Everything the approval-code logger writes, which is the console."""
    from app import host_allowlist

    capture = _Capture()
    logger = logging.getLogger(host_allowlist.CODE_LOGGER_NAME)
    logger.addHandler(capture)
    yield capture
    logger.removeHandler(capture)


@pytest.fixture
def root_log():
    """Everything the root logger writes, which is what bazarr.log receives."""
    capture = _Capture()
    root = logging.getLogger()
    root.addHandler(capture)
    yield capture
    root.removeHandler(capture)


@pytest.fixture
def fresh_state(monkeypatch):
    """A fresh refusal record and approval code for one test.

    The summary timer a test arms is ended, and its turn finished, when the
    test ends and before the environment the test pointed the shared records
    at is restored. A timer left running pays its summary a moment after the
    test saw the line, and the records it then writes resolve their path from
    the environment at that moment: they would land in the next test's
    configuration directory and read there as a line the pair had just spent.
    """
    from app import host_allowlist

    monkeypatch.setattr(
        host_allowlist, "_refusals", host_allowlist.BoundedRefusalRecorder()
    )
    monkeypatch.setattr(
        host_allowlist, "_approval_code", host_allowlist._ApprovalCode()
    )
    yield host_allowlist
    host_allowlist.stop_summary_flushes()


def _app_with_check(config):
    from app.host_allowlist import HostAllowlistMiddleware

    flask_app = Flask(__name__)
    flask_app.config["SECRET_KEY"] = "test-secret-key"

    @flask_app.route("/probe")
    def probe():  # pragma: no cover - only reached when the gate passes
        return "reached"

    @flask_app.route(
        config.general.base_url.rstrip("/") + "/host-approval", methods=["POST"]
    )
    def host_approval():  # pragma: no cover - only reached when the gate passes
        return "approval-route", 200

    flask_app.wsgi_app = HostAllowlistMiddleware(flask_app.wsgi_app, config)
    return flask_app


def _announced_code(console_log):
    """The 16 hex characters of the current approval code, as announced last
    on the console (a code that was used is announced in its place)."""
    for message in reversed(console_log.messages):
        found = re.search(r"\b[0-9a-f]{16}\b", message)
        if found:
            return found.group(0)
    return None


def _build_real_app(monkeypatch):
    """The application as the server builds it: create_app plus both blueprints.

    create_app puts the request-host gate, the forwarded-header middleware and
    the supervisor token wrapper in place; the two blueprints are what
    bazarr/app/server.py registers around it. The Socket.IO state is saved and
    restored by the caller's monkeypatch, as test_logging_filters does,
    because the module's one SocketIO object is shared with the rest of the
    suite.
    """
    from api import api_bp
    from app import app as app_module
    from app import config as config_module
    from app import ui as ui_module
    from app import host_allowlist

    socketio = app_module.socketio
    for name in ("server", "sockio_mw", "async_mode"):
        monkeypatch.setattr(
            socketio, name, getattr(socketio, name, None), raising=False
        )
    monkeypatch.setattr(socketio, "server_options", dict(socketio.server_options))
    monkeypatch.setattr(
        host_allowlist, "_refusals", host_allowlist.BoundedRefusalRecorder()
    )
    monkeypatch.setattr(
        host_allowlist, "_approval_code", host_allowlist._ApprovalCode()
    )

    flask_app = app_module.create_app()
    flask_app.register_blueprint(
        api_bp, url_prefix=config_module.base_url.rstrip("/") + "/api"
    )
    flask_app.register_blueprint(
        ui_module.ui_bp, url_prefix=config_module.base_url.rstrip("/")
    )

    # The api package's import leaves a transaction open on this thread's
    # session, and every request's own begin() would refuse it otherwise.
    from app.database import database as shared_database

    shared_database.close()

    from api.system.account import _login_attempts

    _login_attempts.clear()
    return flask_app, _login_attempts.clear, shared_database.close


@pytest.fixture
def real_factory(monkeypatch):
    """The application as the server builds it, for one test."""
    from auth_test_helpers import seed_bootstrap_admin

    seed_bootstrap_admin(None, monkeypatch)
    flask_app, _reset_login_attempts, _close_database = _build_real_app(monkeypatch)
    yield flask_app
    _reset_login_attempts()
    _close_database()


@pytest.fixture
def shell_template():
    """A build output shaped like the real frontend/index.html.

    The real page carries the injected payload in a non-executable JSON
    script tag (#bazarr-server-inject) hydrated by the external module bundle,
    so the shell tests assert on that element and not on the template marker,
    which the real build renders away. In CI the UI artifact is downloaded
    into frontend/build; a bare checkout has no build, so this writes one
    index.html and removes it again.
    """
    from app import ui

    template = Path(ui.frontend_build_path) / "index.html"
    existed = template.exists()
    if not existed:
        template.parent.mkdir(parents=True, exist_ok=True)
        template.write_text(
            '<!DOCTYPE html>\n<html lang="en">\n  <head>\n    <title>Bazarr+</title>\n  </head>\n'
            "  <body>\n    <noscript>You need to enable JavaScript to run this app.</noscript>\n"
            '    <div id="root"></div>\n'
            '    <script id="bazarr-server-inject" type="application/json">\n'
            "      {{BAZARR_SERVER_INJECT | tojson | safe}}\n"
            "    </script>\n  </body>\n</html>\n",
            encoding="utf-8",
        )
    yield template
    if not existed:
        template.unlink()


# ---------------------------------------------------------------------------
# The policy: which hostnames are recognized
# ---------------------------------------------------------------------------


def test_effective_host_strips_case_ports_brackets_and_a_trailing_dot():
    from app.host_policy import effective_host

    assert effective_host("192.168.1.10:6767") == "192.168.1.10"
    assert effective_host("[::1]:6767") == "::1"
    assert effective_host("::1") == "::1"
    assert effective_host("fe80::1") == "fe80::1"
    assert effective_host("Bazarr.Local:6767") == "bazarr.local"
    assert effective_host("evil.example.com:80") == "evil.example.com"
    assert effective_host("bazarr.") == "bazarr"
    # The port goes first, then one trailing dot.
    assert effective_host("bazarr.example.com.:8443") == "bazarr.example.com"
    assert effective_host("host..") == "host."
    assert effective_host("  ") == ""
    assert effective_host(None) == ""


def test_a_scalar_entry_string_is_read_as_a_list():
    from app.host_policy import normalize_entries

    assert normalize_entries("hand.example.com") == ["hand.example.com"]
    assert normalize_entries("one.example.com, TWO.example.com") == [
        "one.example.com",
        "two.example.com",
    ]
    assert normalize_entries(" , , ") == []


def test_the_approval_form_accepts_only_names_the_allowlist_can_match():
    from app.host_policy import is_approvable_host

    assert is_approvable_host("bazarr.example.com") is True
    assert is_approvable_host("bazarr") is True
    assert is_approvable_host("192.168.1.5") is True
    assert is_approvable_host("fe80::1") is True
    # A wildcard cannot be added through the form, in any spelling.
    assert is_approvable_host("*") is False
    assert is_approvable_host("*.example.com") is False
    assert is_approvable_host("* .example.com") is False
    # Nor can anything that is not a hostname.
    assert is_approvable_host("") is False
    assert is_approvable_host("bad name.example.com") is False
    assert is_approvable_host("<script>alert(1)</script>") is False
    assert is_approvable_host("example.com/path") is False
    assert is_approvable_host(None) is False
    assert is_approvable_host("a" * 254) is False


@pytest.mark.parametrize(
    "remote, trusted_proxy, expected",
    [
        # The setting's default applies when it is absent: loopback may name the
        # hostname, as in the backend.
        ("127.0.0.1", None, True),
        ("192.168.1.5", None, False),
        # An explicitly empty one trusts nobody.
        ("127.0.0.1", "", False),
        # Upstream Bazarr 1.6+ stores trusted_proxy as a YAML list defaulting to [].
        ("127.0.0.1", [], True),
        ("192.168.1.5", [], False),
        ("127.0.0.1", "[]", True),
        ("10.0.0.5", ["10.0.0.5"], True),
        ("10.0.0.9", ["10.0.0.5"], False),
        ("10.0.0.9", ["10.0.0.5", "*"], True),
        # The configured address, and the star.
        ("172.18.0.5", "172.18.0.5", True),
        ("172.18.0.9", "172.18.0.5", False),
        # A mapped IPv6 form matches its IPv4 equivalent at both layers.
        ("::ffff:172.18.0.5", "172.18.0.5", True),
        ("::ffff:172.18.0.5", "172.16.0.0/12", True),
        ("10.0.0.9", "*", True),
        (None, "*", False),
        ("127.0.0.1", "localhost", False),
        # CIDR networks and comma-separated lists match consistently across both layers.
        ("10.0.0.9", "10.0.0.0/8", True),
        ("10.0.0.9", "192.168.0.0/16", False),
        ("10.0.0.9", "10.0.0.8, 10.0.0.9", True),
        ("10.0.0.9", "10.0.0.8, 10.0.0.7", False),
        ("::1", "127.0.0.1, ::1", True),
        ("2001:db8::42", "2001:db8::/32", True),
    ],
)
def test_a_peer_may_name_the_client_hostname_only_as_configured(
    remote, trusted_proxy, expected
):
    from app.host_policy import peer_is_trusted_proxy

    assert peer_is_trusted_proxy(remote, trusted_proxy) is expected


@pytest.mark.parametrize(
    "host",
    [
        "192.168.1.10",
        "127.0.0.1",
        "::1",
        "fe80::1",
        "localhost",
        "bazarr",
        "nas",
        "my.nas.local",
        "x.y.home.arpa",
        "a.internal",
        "b.localhost",
        "media.lan",
    ],
)
def test_the_default_set_answers_local_names(host):
    from app.host_policy import effective_host, in_default_set

    assert in_default_set(effective_host(host)) is True


@pytest.mark.parametrize(
    "host",
    [
        "evil.example.com",
        "bazarr.example.com",
        "example.com",
        "host.publicdns.net",
    ],
)
def test_the_default_set_refuses_names_from_public_dns(host):
    from app.host_policy import effective_host, in_default_set

    assert in_default_set(effective_host(host)) is False


def test_configured_entries_answer_exact_names_and_subdomains():
    from app.host_policy import host_is_allowed

    assert (
        host_is_allowed("bazarr.example.com:6767", ["bazarr.example.com"], {}) is True
    )
    assert host_is_allowed("BAZARR.Example.com", ["bazarr.example.com"], {}) is True
    # An entry may carry the port an operator copied from an address bar.
    assert (
        host_is_allowed("bazarr.example.com", ["bazarr.example.com:6767"], {}) is True
    )
    assert host_is_allowed("a.proxy.example", ["*.proxy.example"], {}) is True
    assert host_is_allowed("a.b.proxy.example", ["*.proxy.example"], {}) is True
    # The bare domain is not one of the wildcard's labels.
    assert host_is_allowed("proxy.example", ["*.proxy.example"], {}) is False
    assert host_is_allowed("other.example", ["*.proxy.example"], {}) is False
    assert host_is_allowed("another.example.com", ["bazarr.example.com"], {}) is False


def test_environment_entries_merge_into_the_allowlist(monkeypatch):
    from app.host_policy import ALLOWED_HOSTS_ENV, host_is_allowed

    monkeypatch.setenv(ALLOWED_HOSTS_ENV, "one.example.com, TWO.example.com")

    assert host_is_allowed("one.example.com:6767", [], None) is True
    assert host_is_allowed("two.example.com", [], None) is True
    assert host_is_allowed("three.example.com", [], None) is False


def test_a_lone_star_answers_every_hostname():
    from app.host_policy import allows_all_hosts, host_is_allowed, normalize_entries

    assert host_is_allowed("anything.example", ["*"], {}) is True
    assert allows_all_hosts(normalize_entries(["*"])) is True
    # A wildcard entry is not the switch.
    assert allows_all_hosts(normalize_entries(["*.example.com"])) is False


# ---------------------------------------------------------------------------
# The middleware in front of Flask
# ---------------------------------------------------------------------------


def test_the_check_runs_only_without_a_configured_login():
    from app.host_allowlist import check_active

    assert check_active(_config()) is True
    assert check_active(_config(auth_type="form")) is False
    assert check_active(_config(auth_type="basic")) is False


def test_a_foreign_host_is_refused_on_the_page_with_neither_key_nor_shell(fresh_state):
    client = _app_with_check(_config()).test_client()

    response = client.get("/probe", headers={"Host": FOREIGN_HOST_HEADER})
    body = response.get_data(as_text=True)

    assert response.status_code == 421
    assert "attacker.example.com" in body
    assert "general.allowed_hosts" in body
    assert "BAZARR_ALLOWED_HOSTS" in body
    assert API_KEY not in body
    # The shell is never handed over: the refusal is a static page.
    assert "reached" not in body
    assert "bazarr-server-inject" not in body
    assert "window.Bazarr" not in body


def test_the_api_answers_json_with_a_reason_code(fresh_state):
    client = _app_with_check(_config()).test_client()

    response = client.get("/api/system/status", headers={"Host": FOREIGN_HOST_HEADER})
    payload = json.loads(response.get_data(as_text=True))

    assert response.status_code == 421
    assert payload["code"] == "host_not_allowed"
    assert payload["host"] == FOREIGN_HOST
    assert API_KEY not in payload["message"]


def test_the_socket_transport_is_refused_too(fresh_state):
    client = _app_with_check(_config()).test_client()

    response = client.get(
        "/api/socket.io/?EIO=4&transport=polling", headers={"Host": FOREIGN_HOST_HEADER}
    )
    payload = json.loads(response.get_data(as_text=True))

    assert response.status_code == 421
    assert payload["code"] == "host_not_allowed"


@pytest.mark.parametrize(
    "host_header",
    [
        "192.168.1.10:6767",
        "127.0.0.1",
        "[::1]:6767",
        "localhost",
        "bazarr:6767",
        "my.nas.local",
        "x.home.arpa",
    ],
)
def test_a_recognized_host_is_admitted(fresh_state, host_header):
    client = _app_with_check(_config()).test_client()

    response = client.get("/probe", headers={"Host": host_header})

    assert response.status_code == 200
    assert response.get_data(as_text=True) == "reached"


def test_a_listed_host_is_admitted_with_or_without_its_port(fresh_state):
    client = _app_with_check(
        _config(allowed_hosts=["bazarr.example.com"])
    ).test_client()

    for host_header in (
        "bazarr.example.com",
        "bazarr.example.com:6767",
        "BAZARR.example.com:80",
    ):
        assert client.get("/probe", headers={"Host": host_header}).status_code == 200


def test_the_middleware_parses_no_forwarded_header_itself(fresh_state):
    """The forwarded-header middleware in create_app replaces the host from
    X-Forwarded-Host for a trusted peer; the gate reads only what it is
    handed and ignores anything else."""
    client = _app_with_check(_config()).test_client()

    response = client.get(
        "/probe", headers={"Host": FOREIGN_HOST_HEADER, "X-Forwarded-Host": "localhost"}
    )

    assert response.status_code == 421


@pytest.mark.parametrize("auth_type", ["form", "basic"])
def test_a_configured_login_switches_the_check_off(fresh_state, auth_type):
    client = _app_with_check(_config(auth_type=auth_type)).test_client()

    response = client.get("/probe", headers={"Host": FOREIGN_HOST_HEADER})

    assert response.status_code == 200


def test_a_lone_star_switches_the_check_off(fresh_state):
    client = _app_with_check(_config(allowed_hosts=["*"])).test_client()

    response = client.get("/probe", headers={"Host": FOREIGN_HOST_HEADER})

    assert response.status_code == 200


def test_only_the_approval_submission_is_exempt_from_the_check(fresh_state):
    """Exactly the one POST the refusal page's form submits is left open; a
    GET or HEAD for the path is judged by its hostname like everything else."""
    client = _app_with_check(_config()).test_client()

    assert (
        client.post("/host-approval", headers={"Host": FOREIGN_HOST_HEADER}).status_code
        == 200
    )
    for method in ("get", "head"):
        response = getattr(client, method)(
            "/host-approval", headers={"Host": FOREIGN_HOST_HEADER}
        )
        body = response.get_data(as_text=True)
        assert response.status_code == 421
        assert "approval-route" not in body
        assert API_KEY not in body


def test_base_url_moves_the_exempt_paths(fresh_state):
    config = _config(base_url="/bazarr")
    client = _app_with_check(config).test_client()

    assert (
        client.post(
            "/bazarr/host-approval", headers={"Host": FOREIGN_HOST_HEADER}
        ).get_data(as_text=True)
        == "approval-route"
    )
    # Every other method and every other spelling is judged like any request.
    assert (
        client.get("/host-approval", headers={"Host": FOREIGN_HOST_HEADER}).status_code
        == 421
    )
    assert (
        client.get(
            "/bazarr/host-approval", headers={"Host": FOREIGN_HOST_HEADER}
        ).status_code
        == 421
    )
    payload = json.loads(
        client.get(
            "/bazarr/api/system/status", headers={"Host": FOREIGN_HOST_HEADER}
        ).get_data(as_text=True)
    )
    assert payload["code"] == "host_not_allowed"


# ---------------------------------------------------------------------------
# The bounded refusal record
# ---------------------------------------------------------------------------


def test_the_refusal_record_and_log_are_bounded(fresh_state):
    """Many distinct hostnames may be refused in quick succession, so the
    record holds the 50 most recently refused ones and the log holds at most
    20 refusal lines and one counting line per hour."""
    recorder = fresh_state.BoundedRefusalRecorder()
    lines = 0

    for index in range(1000):
        if recorder.note(f"h{index}.example.com"):
            lines += 1
        if recorder.take_summary():
            lines += 1

    assert len(recorder.recent(86400)) == 50
    assert lines <= 21


def test_a_repeated_host_moves_to_the_end_of_the_record(fresh_state):
    """The record is the most recently refused, not the first sighted: an
    operator's real proxy hostname, refused again and again, is not pushed out
    by 50 one-off names."""
    recorder = fresh_state.BoundedRefusalRecorder()

    for index in range(50):
        recorder.note(f"h{index}.example.com")
    recorder.note("h0.example.com")
    recorder.note("new.example.com")

    recent = recorder.recent(86400)
    assert recent[:3] == ["new.example.com", "h0.example.com", "h49.example.com"]
    assert "h1.example.com" not in recent


def test_the_per_host_log_pace_survives_record_eviction(fresh_state):
    """Evicting a hostname from the record must not reset its once-per-hour
    log pace."""
    clock = [0]
    recorder = fresh_state.BoundedRefusalRecorder(now=lambda: clock[0])

    assert recorder.note("h0.example.com") is True
    for index in range(1, 120):
        recorder.note(f"h{index}.example.com")
    assert "h0.example.com" not in recorder.recent(86400)

    # Still inside the hour of its last line, so no second one.
    clock[0] = 1800
    assert recorder.note("h0.example.com") is False

    # Past the hour, and the line cap has rolled over with it.
    clock[0] = 3700
    assert recorder.note("h0.example.com") is True


def test_the_summary_counts_the_whole_window(fresh_state):
    """The summary line opens at the first suppressed refusal and reports the
    full window once its hour has run, not the first suppression on its own."""
    clock = [0]
    recorder = fresh_state.BoundedRefusalRecorder(now=lambda: clock[0])

    for index in range(40):
        recorder.note(f"h{index}.example.com")
        # The first suppressed refusal opens the window; nothing is due yet.
        assert recorder.take_summary() is None

    # Due: the count, with the window's two ends for the line to name and
    # its stable ID for whoever carries it next.
    clock[0] = 3600
    count, opened, closed, window_id = recorder.take_summary()
    assert (count, opened, closed) == (20, 0, 3600)
    assert window_id

    # The count is reset, and the next suppression opens a fresh window.
    assert recorder.take_summary() is None
    for index in range(40, 62):
        recorder.note(f"h{index}.example.com")
    assert recorder.take_summary() is None
    clock[0] = 7300
    count, opened, closed, second_id = recorder.take_summary()
    assert (count, opened, closed) == (2, 3600, 7300)
    assert second_id and second_id != window_id


def test_a_due_summary_is_logged_even_when_the_refusals_stop(
    fresh_state, root_log, caplog, monkeypatch, tmp_path
):
    """A stream of refusals that stops does not take its summary with it: the
    next refusal delivers it, and so does a visit to the health list, worded
    by the window the count ran in."""
    from app import host_allowlist

    # The summary line is INFO, as production logging is: configure_logging
    # has the root at INFO, while this suite leaves it at the WARNING default.
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()

    for index in range(25):
        host_allowlist.record_refusal(f"h{index}.example.com", config=config)
    assert recorder.recent(86400) == [
        f"h{index}.example.com" for index in reversed(range(25))
    ]

    # No further refusal: the health list alone delivers the summary. Five
    # of the 25 went past the hour's ceiling of 20 lines.
    clock[0] = 3601
    host_allowlist.health_issues(config)

    opened = time.strftime("%H:%M", time.localtime(0))
    closed = time.strftime("%H:%M", time.localtime(3601))
    summaries = [
        message for message in root_log.messages if "host-refusal log lines" in message
    ]
    assert summaries == [
        f"BAZARR suppressed 5 host-refusal log lines between {opened} and {closed}."
    ]


def test_a_due_summary_is_paid_by_the_backends_timer_when_no_request_arrives(
    fresh_state, root_log, caplog, monkeypatch, tmp_path
):
    """A stream of refusals that stops does not take its summary with it,
    and neither does the silence that follows: no further refusal, no
    report and no visit to the health list arrives to deliver the count,
    so the backend's own paced timer is what pays it, the one the handling
    of the refusals arms beside the approval code the boot announces. The
    pair keeps the one summary the window owes wherever the traffic
    stops."""
    from app import host_allowlist

    # The summary line is INFO, as production logging is: configure_logging
    # has the root at INFO, while this suite leaves it at the WARNING default.
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(host_allowlist, "SUMMARY_FLUSH_PACE_SECONDS", 0.5)
    host_allowlist.stop_summary_flushes()
    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()

    for index in range(25):
        host_allowlist.record_refusal(f"h{index}.example.com", config=config)
    assert recorder.recent(86400) == [
        f"h{index}.example.com" for index in reversed(range(25))
    ]

    # No further refusal and no request of any kind arrives: the handling of
    # the refusals armed the backend's paced timer already, and the boot's
    # own surface, the one the approval code's announcement rides with,
    # finds it armed and adds nothing. The timer delivers the summary once
    # the window's hour has run; the code's own announcement is held back
    # here, hour-paced by the refusals' announcements above, and the arm
    # is not.
    clock[0] = 3601
    host_allowlist.announce_code(config=config)
    opened = time.strftime("%H:%M", time.localtime(0))
    closed = time.strftime("%H:%M", time.localtime(3601))
    for _ in range(300):
        summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        if summaries:
            break
        time.sleep(0.01)

    assert summaries == [
        f"BAZARR suppressed 5 host-refusal log lines between {opened} and {closed}."
    ]


def test_refusals_that_begin_once_the_check_is_switched_on_are_paid_in_the_silence(
    fresh_state, root_log, caplog, monkeypatch, tmp_path
):
    """The check can be switched on with the process live: a boot under a
    configured login never arms the announcement or the timer, and the
    operator then disabling the login lets refusals through that the pair
    is owed summaries for. The handling of those refusals is what arms
    the paced flush, not the boot-time announcement alone, so the window
    the switch lets through is paid in the silence that follows, with no
    request, no report and no visit to the health list to deliver it."""
    from app import host_allowlist

    # The summary line is INFO, as production logging is: configure_logging
    # has the root at INFO, while this suite leaves it at the WARNING default.
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(host_allowlist, "SUMMARY_FLUSH_PACE_SECONDS", 0.5)
    host_allowlist.stop_summary_flushes()
    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config(auth_type="form")

    # The boot runs under a configured login, so the check is not armed and
    # the boot's own surface announces nothing: no refusal is recorded
    # while the check is off, whichever hostname arrives.
    assert host_allowlist.announce_code(config=config) is False
    clock[0] = 5
    host_allowlist.record_refusal("before.example.com", config=config)
    assert recorder.recent(86400) == []

    # The login is disabled with the process live. The refusals that
    # follow are named from here, and the handling that names them arms
    # the flush their window is owed.
    config.auth.type = None
    for index in range(25):
        clock[0] = 10 + index
        host_allowlist.record_refusal(f"late{index}.example.com", config=config)
    assert recorder.recent(86400) == [
        f"late{index}.example.com" for index in reversed(range(25))
    ]
    held = recorder.hour_suppressed_window()
    assert held is not None
    assert held[0] == 5

    # Nothing further arrives, and the silence outlasts the window's hour:
    # the flush the switch armed pays the one summary the window owes, with
    # no request to deliver it.
    clock[0] = 10 + 25 + 3600
    opened = time.strftime("%H:%M", time.localtime(30))
    closed = time.strftime("%H:%M", time.localtime(10 + 25 + 3600))
    for _ in range(600):
        summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        if summaries:
            break
        time.sleep(0.01)

    assert summaries == [
        f"BAZARR suppressed 5 host-refusal log lines between {opened} and {closed}."
    ]


def test_a_refusal_is_recorded_for_the_health_page(fresh_state):
    from app.host_allowlist import health_issues

    fresh_state._refusals.note(FOREIGN_HOST)

    issues = health_issues(_config())
    reported = [issue for issue in issues if "attacker.example.com" in issue["issue"]]

    assert len(reported) == 1
    assert "Allowed Hosts" in reported[0]["issue"]


def test_health_warns_when_the_check_is_switched_off(fresh_state):
    from app.host_allowlist import health_issues

    issues = health_issues(_config(allowed_hosts=["*"]))

    assert any("every hostname" in issue["issue"].lower() for issue in issues)


def test_health_is_quiet_when_a_login_is_configured(fresh_state):
    from app.host_allowlist import health_issues

    fresh_state._refusals.note(FOREIGN_HOST)

    assert health_issues(_config(auth_type="form")) == []


# ---------------------------------------------------------------------------
# The approval code and the approval endpoint
# ---------------------------------------------------------------------------


def test_the_code_reaches_the_console_and_neither_the_page_nor_the_log(
    fresh_state, console_log, root_log
):
    client = _app_with_check(_config()).test_client()

    response = client.get("/probe", headers={"Host": FOREIGN_HOST_HEADER})
    code = _announced_code(console_log)

    assert response.status_code == 421
    assert code is not None
    assert code not in response.get_data(as_text=True)
    # The root logger feeds bazarr.log; the code must never appear there.
    assert code not in " ".join(root_log.messages)


def test_the_code_is_repeated_on_the_console_at_most_once_an_hour(
    fresh_state, console_log
):
    client = _app_with_check(_config()).test_client()

    client.get("/probe", headers={"Host": FOREIGN_HOST_HEADER})
    client.get("/probe", headers={"Host": "second.example.com"})

    announcements = [
        message for message in console_log.messages if "approval code" in message
    ]
    assert len(announcements) == 1
    assert _announced_code(console_log) is not None


@pytest.fixture
def approval_app(monkeypatch):
    from api.system.account import _login_attempts
    from app import host_allowlist, ui

    config = _config()
    state = {"saved": None}

    def fake_save_settings(items):
        for key, value in items:
            if key == "settings-general-allowed_hosts":
                config.general.allowed_hosts = list(value)
        state["saved"] = list(items)
        return True

    monkeypatch.setattr(ui, "settings", config)
    monkeypatch.setattr(ui, "save_settings", fake_save_settings)
    monkeypatch.setattr(ui, "base_url", "")
    # A fresh code and record: the code is announced once an hour, so one left
    # over from an earlier test would swallow this test's announcement.
    monkeypatch.setattr(
        host_allowlist, "_refusals", host_allowlist.BoundedRefusalRecorder()
    )
    monkeypatch.setattr(
        host_allowlist, "_approval_code", host_allowlist._ApprovalCode()
    )

    flask_app = Flask(__name__)
    flask_app.config["SECRET_KEY"] = "test-secret-key"

    @flask_app.route("/probe")
    def probe():  # pragma: no cover - only reached when the gate passes
        return "reached"

    flask_app.register_blueprint(ui.ui_bp)
    flask_app.wsgi_app = host_allowlist.HostAllowlistMiddleware(
        flask_app.wsgi_app, config
    )

    _login_attempts.clear()
    yield flask_app, config, state
    _login_attempts.clear()


def test_the_console_code_allows_a_refused_host(approval_app, console_log):
    flask_app, config, _ = approval_app
    client = flask_app.test_client()

    assert (
        client.get("/probe", headers={"Host": FOREIGN_HOST_HEADER}).status_code == 421
    )
    code = _announced_code(console_log)
    assert code is not None

    approval = client.post(
        "/host-approval",
        headers={"Host": FOREIGN_HOST_HEADER},
        data={"host": FOREIGN_HOST_HEADER, "code": code},
    )

    assert approval.status_code == 302
    assert config.general.allowed_hosts == [FOREIGN_HOST]
    # The gate admits the hostname on the next request, with no restart.
    assert (
        client.get("/probe", headers={"Host": FOREIGN_HOST_HEADER}).status_code == 200
    )


def test_a_used_code_is_replaced_and_the_replacement_is_announced(
    approval_app, console_log
):
    flask_app, config, _ = approval_app
    client = flask_app.test_client()

    client.get("/probe", headers={"Host": FOREIGN_HOST_HEADER})
    code = _announced_code(console_log)
    first = client.post(
        "/host-approval",
        headers={"Host": FOREIGN_HOST_HEADER},
        data={"host": FOREIGN_HOST_HEADER, "code": code},
    )
    assert first.status_code == 302

    # The code just used is gone, and its replacement is on the console
    # straight away: no restart and no further refusal is needed before the
    # next hostname can be allowed.
    second = client.post(
        "/host-approval",
        headers={"Host": "second.example.com"},
        data={"host": "second.example.com", "code": code},
    )
    assert second.status_code == 403
    replacement = _announced_code(console_log)
    assert replacement is not None and replacement != code

    third = client.post(
        "/host-approval",
        headers={"Host": "second.example.com"},
        data={"host": "second.example.com", "code": replacement},
    )
    assert third.status_code == 302
    assert config.general.allowed_hosts == [FOREIGN_HOST, "second.example.com"]


def test_concurrent_submissions_cannot_reuse_the_code(fresh_state, console_log):
    """The comparison, the consumption and the replacement share one lock: a
    code submitted many times in the same moment is accepted exactly once."""
    code = fresh_state._approval_code
    code.announce()
    supplied = _announced_code(console_log)
    assert supplied is not None

    with ThreadPoolExecutor(max_workers=8) as pool:
        answers = list(pool.map(code.verify, [supplied] * 8))

    assert answers.count(True) == 1
    # The replacement is announced, and it is the only code accepted next.
    replacement = _announced_code(console_log)
    assert replacement is not None and replacement != supplied
    assert code.verify(replacement) is True
    assert code.verify("wrong" * 4) is False


def test_a_wrong_code_counts_against_the_login_throttle(approval_app, console_log):
    flask_app, config, _ = approval_app
    client = flask_app.test_client()

    client.get("/probe", headers={"Host": FOREIGN_HOST_HEADER})
    code = _announced_code(console_log)

    for _ in range(5):
        wrong = client.post(
            "/host-approval",
            headers={"Host": FOREIGN_HOST_HEADER},
            data={"host": FOREIGN_HOST_HEADER, "code": "wrong" * 3},
        )
        body = wrong.get_data(as_text=True)
        assert wrong.status_code == 403
        # The error paragraph names the problem; it is never rendered as a
        # second, forwarded hostname.
        assert "Wrong or missing approval code." in body
        assert '<p class="error">' in body
        assert "forwarded hostname" not in body

    throttled = client.post(
        "/host-approval",
        headers={"Host": FOREIGN_HOST_HEADER},
        data={"host": FOREIGN_HOST_HEADER, "code": code},
    )
    body = throttled.get_data(as_text=True)

    assert throttled.status_code == 429
    assert "Too many attempts. Try again in 5 minutes." in body
    assert '<p class="error">' in body
    assert "forwarded hostname" not in body
    assert config.general.allowed_hosts == []


def test_a_star_cannot_be_allowed_through_the_form(approval_app, console_log):
    flask_app, config, _ = approval_app
    client = flask_app.test_client()

    client.get("/probe", headers={"Host": FOREIGN_HOST_HEADER})
    code = _announced_code(console_log)

    for host in (
        "*",
        "*.example.com",
        "bad name.example.com",
        "<script>alert(1)</script>",
    ):
        response = client.post(
            "/host-approval",
            headers={"Host": FOREIGN_HOST_HEADER},
            data={"host": host, "code": code},
        )
        body = response.get_data(as_text=True)
        assert response.status_code == 403, host
        assert "That hostname cannot be allowed." in body, host
        assert "forwarded hostname" not in body, host
        assert config.general.allowed_hosts == [], host


def test_a_failed_save_names_the_problem_on_the_page(
    approval_app, console_log, monkeypatch
):
    """The recovery surface's fourth refusal: a save that fails tells the
    operator so on the page, in the error paragraph, instead of rendering
    the message as a second, forwarded hostname."""
    from app import ui

    flask_app, config, _ = approval_app
    client = flask_app.test_client()
    client.get("/probe", headers={"Host": FOREIGN_HOST_HEADER})
    code = _announced_code(console_log)

    def broken_save(items):
        raise ValueError("the save is refused")

    monkeypatch.setattr(ui, "save_settings", broken_save)
    response = client.post(
        "/host-approval",
        headers={"Host": FOREIGN_HOST_HEADER},
        data={"host": FOREIGN_HOST, "code": code},
    )
    body = response.get_data(as_text=True)

    assert response.status_code == 503
    assert "The hostname could not be saved. Try again." in body
    assert '<p class="error">' in body
    assert "forwarded hostname" not in body


def test_the_approval_endpoint_answers_404_once_a_login_is_configured(monkeypatch):
    from app import ui

    config = _config(auth_type="form")
    monkeypatch.setattr(ui, "settings", config)
    flask_app = Flask(__name__)
    flask_app.config["SECRET_KEY"] = "test-secret-key"
    flask_app.register_blueprint(ui.ui_bp)

    response = flask_app.test_client().post(
        "/host-approval", data={"host": "x.example.com"}
    )

    assert response.status_code == 404


# ---------------------------------------------------------------------------
# The settings and health surfaces
# ---------------------------------------------------------------------------


class _FakeUpdate:
    def values(self, **_kwargs):
        return self


@pytest.fixture
def saveable(monkeypatch):
    """save_settings with the disk write and the database stubbed out, as the
    other settings round-trip suites do. The validators stay real, because the
    point here is what they accept."""
    from app import config

    monkeypatch.setattr(config, "write_config", lambda: True)
    monkeypatch.setattr(config, "validate_log_regex", lambda: None)
    monkeypatch.setitem(
        sys.modules,
        "app.database",
        SimpleNamespace(
            database=SimpleNamespace(execute=lambda statement: None),
            update=lambda _model: _FakeUpdate(),
            System=object,
        ),
    )
    return config


def test_a_one_entry_allowed_hosts_list_round_trips_through_the_settings_save(saveable):
    """A list saved through the settings editor stays a list: without the
    array-keys entry, one hostname would collapse into a bare string."""
    original = saveable.settings.general.allowed_hosts
    try:
        saveable.save_settings(
            [("settings-general-allowed_hosts", ["one.example.com"])]
        )
        assert saveable.settings.general.allowed_hosts == ["one.example.com"]
        saveable.settings.validators.validate()
    finally:
        saveable.settings.general.allowed_hosts = original


def test_a_scalar_allowed_hosts_hand_edit_stays_a_list():
    """config.yaml names one hostname most naturally as a scalar; the
    validator reads it as a one-entry list instead of resetting it to none."""
    from app.config import settings

    original = settings.general.allowed_hosts
    try:
        settings.set("general.allowed_hosts", "hand.example.com")
        settings.validators.validate()
        assert settings.general.allowed_hosts == ["hand.example.com"]
    finally:
        settings.set("general.allowed_hosts", original)


def test_get_health_issues_reports_a_refused_host(
    schema_session, monkeypatch, fresh_state
):
    """The System > Status list carries the hostnames the gate refused."""
    from utilities import health as health_module

    monkeypatch.setattr(health_module, "database", schema_session)
    fresh_state._refusals.note(FOREIGN_HOST)

    issues = health_module.get_health_issues()
    reported = [issue for issue in issues if FOREIGN_HOST in issue["issue"]]

    assert len(reported) == 1
    assert "Allowed Hosts" in reported[0]["issue"]


# ---------------------------------------------------------------------------
# The gate through the real application factory
# ---------------------------------------------------------------------------


REAL_FOREIGN_TARGETS = [
    "/",
    "/settings",
    "/host-approval",
    "/api/system/status",
    "/assets/app.js",
    "/api/socket.io/?EIO=4&transport=polling",
]


def _real_apikey():
    from app.config import settings

    return settings.auth.apikey


def test_the_real_application_refuses_a_foreign_host_everywhere(
    real_factory, shell_template
):
    client = real_factory.test_client()
    apikey = _real_apikey()

    for path in REAL_FOREIGN_TARGETS:
        for method in ("get", "head"):
            response = getattr(client, method)(
                path, headers={"Host": FOREIGN_HOST_HEADER}
            )
            body = response.get_data(as_text=True)
            assert response.status_code == 421, (path, method)
            assert apikey not in body, (path, method)
            assert "bazarr-server-inject" not in body, (path, method)
            assert "window.Bazarr" not in body, (path, method)
            # The answer names the hostname and the ways in.
            if method == "get":
                assert FOREIGN_HOST in body, path
                assert "host_not_allowed" in body or "general.allowed_hosts" in body, (
                    path
                )


def _shell_payload(body):
    """The settings the shell was injected with, parsed out of the page."""
    found = re.search(
        r'<script\s+id="bazarr-server-inject"\s+type="application/json">\s*(.*?)\s*</script>',
        body,
        re.DOTALL,
    )
    assert found, "the page carries no injected payload"
    return json.loads(found.group(1))


def test_the_real_application_answers_a_recognized_host_with_the_shell(
    real_factory, shell_template
):
    """The page parses the injected payload with its own script, so the
    settings the shell needs are in the body as content, not as the template
    marker the build renders away."""
    client = real_factory.test_client()
    apikey = _real_apikey()

    response = client.get("/", headers={"Host": "bazarr:6767"})
    body = response.get_data(as_text=True)

    assert response.status_code == 200
    assert 'id="bazarr-server-inject"' in body
    assert _shell_payload(body)["apiKey"] == apikey


def test_a_login_mode_leaves_the_unauthenticated_shell_without_the_key(
    real_factory, shell_template
):
    from app.config import settings

    client = real_factory.test_client()
    original = settings.auth.type
    try:
        settings.set("auth.type", "form")
        response = client.get("/", headers={"Host": FOREIGN_HOST_HEADER})
        body = response.get_data(as_text=True)
    finally:
        settings.set("auth.type", original)

    assert response.status_code == 200
    assert 'id="bazarr-server-inject"' in body
    assert "apiKey" not in _shell_payload(body)


def test_the_forwarded_host_is_believed_only_from_the_trusted_proxy(
    real_factory, shell_template
):
    """Through the real forwarded-header middleware: a trusted peer may name
    the hostname, and then both the name it carried and the name it was given
    have to pass. Any other peer's forwarded headers never arrive."""
    client = real_factory.test_client()

    # The test client's peer is loopback, which the default trusted_proxy
    # names: the forwarded host is believed, and both are judged.
    assert (
        client.get(
            "/",
            headers={"Host": FOREIGN_HOST_HEADER, "X-Forwarded-Host": "localhost:6767"},
        ).status_code
        == 421
    )
    assert (
        client.get(
            "/",
            headers={"Host": "localhost:6767", "X-Forwarded-Host": FOREIGN_HOST_HEADER},
        ).status_code
        == 421
    )
    assert (
        client.get(
            "/",
            headers={"Host": "localhost:6767", "X-Forwarded-Host": "nas.local:6767"},
        ).status_code
        == 200
    )

    # Any other peer: the forwarded headers are stripped before the gate,
    # and only the hostname it sent decides.
    client.environ_base["REMOTE_ADDR"] = "192.168.1.50"
    assert (
        client.get(
            "/",
            headers={"Host": FOREIGN_HOST_HEADER, "X-Forwarded-Host": "localhost:6767"},
        ).status_code
        == 421
    )
    assert (
        client.get(
            "/",
            headers={"Host": "localhost:6767", "X-Forwarded-Host": FOREIGN_HOST_HEADER},
        ).status_code
        == 200
    )


def test_the_approval_path_get_is_refused_under_a_base_url_too(
    real_factory, shell_template
):
    """With a base_url configured the exemption moves with it, and still
    covers only the one POST: a GET for the path, at the base or at the root,
    carries no shell."""
    from app.config import settings

    client = real_factory.test_client()
    original = settings.general.base_url
    try:
        settings.set("general.base_url", "/bazarr")
        for method in ("get", "head"):
            for path in ("/bazarr/host-approval", "/host-approval"):
                response = getattr(client, method)(
                    path, headers={"Host": FOREIGN_HOST_HEADER}
                )
                body = response.get_data(as_text=True)
                assert response.status_code == 421, (method, path)
                assert _real_apikey() not in body
                assert "bazarr-server-inject" not in body
                assert "window.Bazarr" not in body
    finally:
        settings.set("general.base_url", original)


def test_the_boot_announcement_writes_to_the_console_only(
    fresh_state, console_log, root_log
):
    """server.py calls this once at boot; the console is the only place the
    code appears, and the logger that carries it never reaches the root."""
    from app import host_allowlist

    assert host_allowlist.announce_code() is True
    code = _announced_code(console_log)

    assert code is not None
    assert code not in " ".join(root_log.messages)
    assert logging.getLogger(host_allowlist.CODE_LOGGER_NAME).propagate is False


def test_a_thousand_refused_hosts_leave_the_log_bounded(
    real_factory, console_log, root_log
):
    """The ceiling the bounds set: at most 21 refusal-path lines in the log
    that bazarr.log is fed from, the hour's 20 per-host lines plus the one
    summary line, and at most one code line on the console."""
    client = real_factory.test_client()

    for index in range(1000):
        assert (
            client.get("/", headers={"Host": f"h{index}.example.com"}).status_code
            == 421
        )

    refusal_lines = [
        message
        for message in root_log.messages
        if "refused a request for an unrecognized host" in message
        or "suppressed" in message
    ]
    code_lines = [
        message for message in console_log.messages if "approval code" in message
    ]

    assert len(refusal_lines) <= 21
    assert len(code_lines) == 1


def test_the_code_is_absent_from_the_log_endpoints(
    real_factory, console_log, monkeypatch
):
    """The two ways an operator reads the log over HTTP: neither carries the
    approval code, while both carry the refusal line that belongs there."""
    from app.logger import FileHandlerFormatter
    from utilities.central import get_log_file_path

    client = real_factory.test_client()
    handler = logging.FileHandler(get_log_file_path(), encoding="utf-8")
    handler.setFormatter(
        FileHandlerFormatter(
            "%(asctime)s|%(levelname)-8s|%(name)-32s|%(message)s|", "%Y-%m-%d %H:%M:%S"
        )
    )
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        assert client.get("/", headers={"Host": FOREIGN_HOST_HEADER}).status_code == 421
    finally:
        root.removeHandler(handler)
        handler.close()

    code = _announced_code(console_log)
    assert code is not None

    download = client.get("/bazarr.log", headers={"Host": "bazarr:6767"})
    assert download.status_code == 200
    assert FOREIGN_HOST in download.get_data(as_text=True)
    assert code not in download.get_data(as_text=True)

    from app.config import settings

    page = client.get(
        "/api/system/logs?limit=500",
        headers={"Host": "bazarr:6767", "X-API-KEY": settings.auth.apikey},
    )
    assert page.status_code == 200
    body = page.get_data(as_text=True)
    assert FOREIGN_HOST in body
    assert code not in body


def test_the_front_listener_report_records_the_host_and_announces(
    real_factory, console_log, monkeypatch
):
    """The report the Docker supervisor's refusals arrive through: with the
    supervisor token it records the hostname and announces the code, and
    without the right token it changes nothing."""
    from app import host_allowlist
    from app.config import settings

    client = real_factory.test_client()
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "supervisor-token")

    wrong = client.post(
        "/_supervisor/host_refusal",
        headers={"Host": "127.0.0.1:6767", "X-Bazarr-Supervisor-Token": "wrong"},
        data={"host": "front.example.com"},
    )
    assert wrong.status_code == 403
    assert host_allowlist.health_issues(settings) == []

    report = client.post(
        "/_supervisor/host_refusal",
        headers={
            "Host": "127.0.0.1:6767",
            "X-Bazarr-Supervisor-Token": "supervisor-token",
        },
        data={"host": "front.example.com"},
    )
    assert report.status_code == 204

    issues = host_allowlist.health_issues(settings)
    assert any("front.example.com" in issue["issue"] for issue in issues)
    assert _announced_code(console_log) is not None


def test_a_report_of_a_refusal_the_console_already_named_writes_no_second_line(
    tmp_path, real_factory, root_log, monkeypatch
):
    """The report of a refusal the front listener named on its own console
    while the backend could not be told carries the time of that line: the
    hostname is recorded and the code is announced all the same, but no
    second line is written for it within that hour. A carried time past the
    hour suppresses nothing."""
    from app import host_allowlist
    from app.config import settings

    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    client = real_factory.test_client()
    headers = {
        "Host": "127.0.0.1:6767",
        "X-Bazarr-Supervisor-Token": "supervisor-token",
    }

    report = client.post(
        "/_supervisor/host_refusal",
        headers=headers,
        data={"host": "front.example.com", "logged": repr(time.time() - 60)},
    )
    assert report.status_code == 204

    issues = host_allowlist.health_issues(settings)
    assert any("front.example.com" in issue["issue"] for issue in issues)
    refused = [
        message for message in root_log.messages if "refused a request" in message
    ]
    assert refused == []

    # Past the carried hour, the backend's own line is written.
    report = client.post(
        "/_supervisor/host_refusal",
        headers=headers,
        data={"host": "late.example.com", "logged": repr(time.time() - 3700)},
    )
    assert report.status_code == 204
    refused = [
        message for message in root_log.messages if "refused a request" in message
    ]
    assert len(refused) == 1
    assert "late.example.com" in refused[0]


def test_a_refusal_names_the_hostname_that_failed_and_recovers_from_it(
    real_factory, shell_template, console_log, monkeypatch
):
    """Raw Host refused while the forwarded host would pass: the page, the
    form's hidden field and the record all name the failing one, so the code
    the operator enters approves a hostname that actually opens the door. The
    passing one approves nothing and the request stays refused."""
    from app import ui
    from app.config import settings

    original = list(settings.general.allowed_hosts)

    def fake_save(items):
        for key, value in items:
            if key == "settings-general-allowed_hosts":
                settings.set("general.allowed_hosts", list(value))
        return True

    monkeypatch.setattr(ui, "save_settings", fake_save)
    client = real_factory.test_client()
    try:
        # The test client's peer is loopback, which the default
        # trusted_proxy names, so the forwarded host is believed.
        response = client.get(
            "/",
            headers={
                "Host": FOREIGN_HOST_HEADER,
                "X-Forwarded-Host": "bazarr.local:6767",
            },
        )
        body = response.get_data(as_text=True)

        assert response.status_code == 421
        assert FOREIGN_HOST in body
        assert "bazarr.local" not in body
        assert f'value="{FOREIGN_HOST}"' in body
        code = _announced_code(console_log)
        assert code is not None

        approval = client.post(
            "/host-approval",
            headers={"Host": FOREIGN_HOST_HEADER},
            data={"host": FOREIGN_HOST, "code": code},
        )
        assert approval.status_code == 302

        # The gate admits the request now, with no restart.
        admitted = client.get(
            "/",
            headers={
                "Host": FOREIGN_HOST_HEADER,
                "X-Forwarded-Host": "bazarr.local:6767",
            },
        )
        assert admitted.status_code == 200
    finally:
        settings.set("general.allowed_hosts", original)


def test_a_request_with_two_refused_hostnames_names_both(real_factory):
    from app import host_allowlist

    client = real_factory.test_client()

    page = client.get(
        "/",
        headers={
            "Host": "first.example.com:6767",
            "X-Forwarded-Host": "second.example.com",
        },
    )
    body = page.get_data(as_text=True)
    assert page.status_code == 421
    assert "first.example.com" in body
    assert "second.example.com" in body
    assert "forwarded hostname" in body
    # The form names the first one, which is the one to allow.
    assert 'value="first.example.com"' in body

    payload = json.loads(
        client.get(
            "/api/system/status",
            headers={
                "Host": "first.example.com:6767",
                "X-Forwarded-Host": "second.example.com",
            },
        ).get_data(as_text=True)
    )
    assert payload["host"] == "first.example.com"
    assert payload["also_refused"] == "second.example.com"

    # The health record holds both: each hostname the request carried is one
    # the operator may have to allow, each within its own bounds.
    recorded = host_allowlist._refusals.recent(86400)
    assert "first.example.com" in recorded
    assert "second.example.com" in recorded


def test_the_refusal_page_instructs_two_entries_and_a_valid_environment_value(
    real_factory,
):
    """A request that carried two refused hostnames is allowed as two
    entries, and the refusal page says so: the composite display string
    names the arrival, never the allowlist, because an entry that reads
    first.example.com (and its forwarded hostname second.example.com)
    matches neither hostname. The page names each hostname as its own
    entry, gives the one environment value that carries both, and says
    the approval code approves one hostname per submission, with the
    form below carrying the first."""
    from app import host_allowlist

    client = real_factory.test_client()
    page = client.get(
        "/",
        headers={
            "Host": "first.example.com:6767",
            "X-Forwarded-Host": "second.example.com",
        },
    )
    body = page.get_data(as_text=True)
    assert page.status_code == 421
    assert "first.example.com" in body
    assert "second.example.com" in body
    assert "forwarded hostname" in body
    # The arrival sentence keeps the composite name, and the instructions
    # below it allow the two hostnames as the two entries they are.
    assert (
        "add <code>first.example.com</code> and <code>second.example.com</code>" in body
    )
    assert (
        f"{host_allowlist.ALLOWED_HOSTS_ENV}=first.example.com,second.example.com"
        in body
    )
    assert "one hostname per submission" in body
    # The form names the first one, which is the one to allow.
    assert 'value="first.example.com"' in body
    assert "add <code>first.example.com (and" not in body


def test_a_request_that_carries_one_name_twice_names_it_once(real_factory):
    """Host and forwarded hostname that are the same name, modulo a port or
    case, are one refusal: the page names it once, the JSON carries no
    second hostname, and the record holds one entry."""
    from app import host_allowlist

    client = real_factory.test_client()

    page = client.get(
        "/",
        headers={
            "Host": "same.example.com:6767",
            "X-Forwarded-Host": "SAME.example.com:443",
        },
    )
    body = page.get_data(as_text=True)
    assert page.status_code == 421
    assert "same.example.com" in body
    assert "forwarded hostname" not in body

    payload = json.loads(
        client.get(
            "/api/system/status",
            headers={
                "Host": "same.example.com:6767",
                "X-Forwarded-Host": "SAME.example.com:443",
            },
        ).get_data(as_text=True)
    )
    assert "also_refused" not in payload

    assert host_allowlist._refusals.recent(86400) == ["same.example.com"]


def test_a_request_with_no_host_header_is_refused(real_factory, shell_template):
    """A request that carries no Host header is refused at this layer too,
    whatever a trusted proxy's forwarded header would have put in its place:
    the raw host is read by presence, so the header the forwarded-header
    middleware may have replaced never stands in for the one the request
    never carried."""
    from werkzeug.test import EnvironBuilder

    def answer(headers=None):
        environ = EnvironBuilder(path="/", headers=headers or {}).get_environ()
        environ["REMOTE_ADDR"] = "127.0.0.1"
        environ.pop("HTTP_HOST", None)
        captured = []
        body = b"".join(
            real_factory(
                environ,
                lambda status, response_headers: captured.append(
                    (status, dict(response_headers))
                ),
            )
        )
        return captured[0][0], body.decode("utf-8", "replace")

    status, body = answer()
    assert status.startswith("421")
    assert "carried no hostname" in body

    # The trusted peer's forwarded hostname is judged with the request, but
    # it cannot stand in for the Host header the request never carried.
    status, body = answer({"X-Forwarded-Host": "bazarr.local"})
    assert status.startswith("421")
    assert "carried no hostname" in body


def test_the_approval_submission_is_served_at_the_root_under_a_base_url(
    monkeypatch, console_log
):
    """A proxy that strips the install's base_url prefix reaches the approval
    form at the root; create_app serves the same submission there, so the
    recovery works through the stripped path as well, at both layers."""
    from app import app as app_module
    from app import config as config_module
    from app import ui
    from app.config import settings

    saved = []
    monkeypatch.setattr(ui, "save_settings", lambda items: saved.extend(items) or True)
    original_base = settings.general.base_url
    original_hosts = list(settings.general.allowed_hosts)
    settings.set("general.base_url", "/bazarr")
    monkeypatch.setattr(config_module, "base_url", "/bazarr")
    monkeypatch.setattr(app_module, "base_url", "/bazarr")
    flask_app, reset_logins, close_database = _build_real_app(monkeypatch)
    client = flask_app.test_client()
    try:
        refused = client.get("/bazarr/", headers={"Host": FOREIGN_HOST_HEADER})
        body = refused.get_data(as_text=True)
        assert refused.status_code == 421
        assert 'action="/bazarr/host-approval"' in body

        code = _announced_code(console_log)
        assert code is not None
        at_root = client.post(
            "/host-approval",
            headers={"Host": FOREIGN_HOST_HEADER},
            data={"host": FOREIGN_HOST, "code": code},
        )
        assert at_root.status_code == 302
        assert saved == [("settings-general-allowed_hosts", [FOREIGN_HOST])]
    finally:
        settings.set("general.base_url", original_base)
        settings.set("general.allowed_hosts", original_hosts)
        reset_logins()
        close_database()


@pytest.mark.asyncio
async def test_an_approval_goes_through_the_real_save_and_reaches_a_fresh_listener(
    real_factory, console_log, monkeypatch
):
    """The approval's save is the real settings save: config.yaml on disk
    carries the hostname, and a front listener started over that same file,
    with no other way of knowing, admits the hostname on the next request."""
    from app.config import settings

    config_dir = os.environ["BAZARR_CONFIG_DIR"].strip()
    config_file = Path(config_dir) / "config" / "config.yaml"
    before = config_file.read_bytes() if config_file.exists() else None
    original = list(settings.general.allowed_hosts)
    client = real_factory.test_client()
    try:
        assert client.get("/", headers={"Host": FOREIGN_HOST_HEADER}).status_code == 421
        code = _announced_code(console_log)
        assert code is not None

        approval = client.post(
            "/host-approval",
            headers={"Host": FOREIGN_HOST_HEADER},
            data={"host": FOREIGN_HOST, "code": code},
        )
        assert approval.status_code == 302
        assert settings.general.allowed_hosts == [FOREIGN_HOST]

        # The disk carries it, in the shape the Docker supervisor reads.
        saved = yaml.safe_load(config_file.read_text(encoding="utf-8")) or {}
        assert FOREIGN_HOST in (saved.get("general", {}) or {}).get("allowed_hosts", [])

        # A front listener over that config file, nothing else told anything.
        monkeypatch.setattr(supervisor, "proxy_handler", _proxy_marker)
        front = TestClient(
            TestServer(supervisor.create_app(str(config_dir), _Backend()))
        )
        await front.start_server()
        try:
            response = await front.get("/", headers={"Host": FOREIGN_HOST_HEADER})
            body = await response.text()
        finally:
            await front.close()

        assert response.status == 200
        assert body == "proxied"
    finally:
        settings.set("general.allowed_hosts", original)
        if before is not None:
            config_file.write_bytes(before)
        else:
            config_file.unlink(missing_ok=True)


def test_the_configured_server_honours_the_trusted_proxy_over_a_real_socket(
    real_factory, shell_template, monkeypatch
):
    """The wiring server.py builds, serving requests over a real waitress
    socket. The loopback peer is the configured trusted_proxy, so the
    forwarded host, scheme and address arrive at the app, and both of the
    request's hostnames are judged. With the server's own default
    clear_untrusted_proxy_headers, waitress would strip the forwarded headers
    in front of the app and none of that would be true."""
    from waitress.server import create_server

    from app import authz
    from app.app import waitress_server_options

    monkeypatch.setitem(authz.ROUTES, "_waitress_probe", {"GET": authz.PUBLIC})

    # The options the server passes are the wiring under test.
    options = waitress_server_options()
    assert options["clear_untrusted_proxy_headers"] is False
    assert "trusted_proxy" not in options

    seen = []

    @real_factory.route("/_waitress_probe")
    def probe():  # pragma: no cover - only reached when the gate passes
        from flask import request

        seen.append((request.host, request.scheme, request.remote_addr))
        return "ok"

    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    server = create_server(
        real_factory, host="127.0.0.1", port=port, threads=4, **options
    )

    def serve():
        try:
            server.run()
        except OSError:
            # The production loop closes on the same Errno 9 this shutdown
            # races in; here it only means the test is done with the server.
            pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:

        def get(path, host, **forwarded):
            headers = {"Host": host}
            headers.update(forwarded)
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            connection.request("GET", path, headers=headers)
            response = connection.getresponse()
            body = response.read().decode("utf-8", "replace")
            connection.close()
            return response.status, body

        # The loopback peer's forwarded host, scheme and address arrive.
        status, _ = get(
            "/_waitress_probe",
            "localhost",
            **{
                "X-Forwarded-Host": "bazarr.local",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-For": "10.1.2.3",
            },
        )
        assert status == 200
        assert seen[-1] == ("bazarr.local", "https", "10.1.2.3")

        # Both hostnames are judged, over the real socket as over the test
        # client, and a refusal names the failing one.
        status, body = get(
            "/", "attacker.example.com", **{"X-Forwarded-Host": "bazarr.local"}
        )
        assert status == 421
        assert "attacker.example.com" in body
        status, body = get(
            "/", "localhost", **{"X-Forwarded-Host": "attacker.example.com"}
        )
        assert status == 421
        assert "attacker.example.com" in body
        assert "bazarr-server-inject" not in body
        assert "window.Bazarr" not in body

        status, body = get(
            "/_waitress_probe", "localhost", **{"X-Forwarded-Host": "bazarr.local"}
        )
        assert status == 200
    finally:
        server.close()
        thread.join(timeout=10)


def test_the_boot_sequence_announces_the_code_to_the_console_only(tmp_path):
    """The wiring bazarr/main.py runs at boot: logging configured, then
    app.server imported, which builds the app and announces the code. The
    console the process runs in carries the code, and the bazarr.log the
    same boot wrote never does."""
    repo = Path(__file__).resolve().parents[2]
    bazarr_dir = repo / "bazarr"
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    for subdirectory in ("backup", "cache", "config", "db", "log", "restore"):
        (tmp_path / subdirectory).mkdir()

    env = dict(os.environ)
    env.update(
        {
            "PYTHONPATH": os.pathsep.join((str(bazarr_dir), str(repo / "custom_libs"))),
            "BAZARR_CONFIG_DIR": str(tmp_path),
            # init.py sets this before app.server is imported in the real boot,
            # and the log paths under it are read while the module loads.
            "BAZARR_ROOT": str(tmp_path),
            "BAZARR_VERSION": "test",
            "SZ_USER_AGENT": "test",
            "NO_CLI": "false",
        }
    )
    env.pop("PYTEST_CURRENT_TEST", None)

    boot = subprocess.run(
        [
            sys.executable,
            "-c",
            "from app.logger import configure_logging\n"
            "configure_logging()\n"
            "import app.server\n"
            # The real server's own adjustment, from the options it is built
            # with: the clearing waitress would do in front of the app's own
            # forwarded-header parsing has to be off on the object it built.
            "print('server clear_untrusted_proxy_headers:',\n"
            "      app.server.webserver.server.adj.clear_untrusted_proxy_headers)\n",
            "--port",
            str(port),
        ],
        cwd=str(repo),
        env=env,
        capture_output=True,
        timeout=300,
    )

    console = (boot.stdout + boot.stderr).decode("utf-8", "replace")
    assert boot.returncode == 0, console[-4000:]
    assert "server clear_untrusted_proxy_headers: False" in console

    # The code is announced in a line of its own shape, and that shape is
    # where the code is read from, not the first hex-looking token around.
    code_lines = [
        line
        for line in console.splitlines()
        if "approval code for refused hostnames: " in line
    ]
    assert code_lines, console[-4000:]
    code = re.search(
        r"approval code for refused hostnames: ([0-9a-f]{16})", code_lines[-1]
    ).group(1)

    log_file = tmp_path / "log" / "bazarr.log"
    assert log_file.exists()
    assert code not in log_file.read_text(encoding="utf-8", errors="replace")


# ---------------------------------------------------------------------------
# The supervisor's share of the check
# ---------------------------------------------------------------------------


def test_the_supervisor_decision_matrix():
    decision = supervisor.host_check_decision

    # A direct client is judged by the hostname it sent, and the refusal
    # names that hostname.
    assert decision(
        request_host="attacker.example.com:6767",
        remote="192.168.1.10",
        forwarded_host="",
        auth_type=None,
        trusted_proxy=None,
        allowed_hosts=[],
    ) == (False, ["attacker.example.com"])
    assert decision(
        request_host="192.168.1.10:6767",
        remote="192.168.1.10",
        forwarded_host="",
        auth_type=None,
        trusted_proxy=None,
        allowed_hosts=[],
    ) == (True, [])
    # The forwarded host is believed only from the configured proxy address.
    assert decision(
        request_host="upstream:6767",
        remote="172.18.0.5",
        forwarded_host="attacker.example.com:443",
        auth_type=None,
        trusted_proxy="172.18.0.5",
        allowed_hosts=[],
    ) == (False, ["attacker.example.com"])
    assert decision(
        request_host="upstream:6767",
        remote="172.18.0.5",
        forwarded_host="bazarr.local",
        auth_type=None,
        trusted_proxy="172.18.0.5",
        allowed_hosts=[],
    ) == (True, [])
    # From any other address the forwarded header is not believed.
    assert decision(
        request_host="attacker.example.com:6767",
        remote="10.0.0.9",
        forwarded_host="localhost",
        auth_type=None,
        trusted_proxy="172.18.0.5",
        allowed_hosts=[],
    ) == (False, ["attacker.example.com"])
    # A configured login switches the check off, as it does in the backend.
    assert decision(
        request_host="attacker.example.com",
        remote="192.168.1.10",
        forwarded_host="",
        auth_type="form",
        trusted_proxy=None,
        allowed_hosts=[],
    ) == (True, [])
    # A listed hostname or the switch answers it.
    assert decision(
        request_host="proxy.example.com",
        remote="192.168.1.10",
        forwarded_host="",
        auth_type=None,
        trusted_proxy=None,
        allowed_hosts=["proxy.example.com"],
    ) == (True, [])
    assert decision(
        request_host="anything.example",
        remote="192.168.1.10",
        forwarded_host="",
        auth_type=None,
        trusted_proxy=None,
        allowed_hosts=["*"],
    ) == (True, [])
    # An absent trusted_proxy keeps the backend's loopback default; an
    # explicitly empty one trusts nobody, so the forwarded host that would
    # pass is never believed.
    assert decision(
        request_host="upstream:6767",
        remote="127.0.0.1",
        forwarded_host="bazarr.local",
        auth_type=None,
        trusted_proxy=None,
        allowed_hosts=[],
    ) == (True, [])
    assert decision(
        request_host="attacker.example.com:6767",
        remote="127.0.0.1",
        forwarded_host="localhost",
        auth_type=None,
        trusted_proxy="",
        allowed_hosts=[],
    ) == (False, ["attacker.example.com"])
    # When a forwarded host is believed, both hostnames are judged, and a
    # refusal names the one that failed, not the one that passed.
    assert decision(
        request_host="localhost:6767",
        remote="172.18.0.5",
        forwarded_host="attacker.example.com",
        auth_type=None,
        trusted_proxy="172.18.0.5",
        allowed_hosts=[],
    ) == (False, ["attacker.example.com"])
    assert decision(
        request_host="attacker.example.com:6767",
        remote="172.18.0.5",
        forwarded_host="second.example.com",
        auth_type=None,
        trusted_proxy="172.18.0.5",
        allowed_hosts=[],
    ) == (False, ["attacker.example.com", "second.example.com"])
    assert decision(
        request_host="localhost:6767",
        remote="127.0.0.1",
        forwarded_host="bazarr.local",
        auth_type=None,
        trusted_proxy=None,
        allowed_hosts=[],
    ) == (True, [])
    # A request that carried no hostname is refused, at this layer too.
    assert decision(
        request_host="",
        remote="192.168.1.10",
        forwarded_host="",
        auth_type=None,
        trusted_proxy=None,
        allowed_hosts=[],
    ) == (False, [""])


class _Backend:
    def __init__(self, state="running"):
        self.state = state

    def get_status(self):
        return {"state": self.state, "stage_index": 0}


async def _proxy_marker(request):
    return web.Response(text="proxied")


def _write_supervisor_config(tmp_path, text=None):
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "config.yaml").write_text(
        text if text is not None else "general: {}\nauth: {}\n", encoding="utf-8"
    )


async def _supervisor_client(tmp_path, monkeypatch, text=None):
    """A started front listener over a throwaway config, proxying to a marker.

    The TestClient must be built inside a running loop, so this is a coroutine
    each test starts and closes rather than a fixture. The configuration
    directory the pair's records resolve through is the throwaway one as
    well, so no record a row writes outlives the row: the records the two
    processes share are keyed by identity and never collide across rows,
    while the record of the pair's summary emission moments is keyed by
    time, and a row that reads an earlier row's moments would hold its own
    payments back on a ceiling another row's pair already spent.
    """
    _write_supervisor_config(tmp_path, text)
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(supervisor, "proxy_handler", _proxy_marker)

    app = supervisor.create_app(str(tmp_path), _Backend())
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


@pytest.mark.asyncio
async def test_the_supervisor_refuses_a_foreign_host(tmp_path, monkeypatch):
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        response = await client.get("/", headers={"Host": FOREIGN_HOST_HEADER})
        body = await response.text()
    finally:
        await client.close()

    assert response.status == 421
    assert "attacker.example.com" in body
    assert "general.allowed_hosts" in body
    assert "BAZARR_ALLOWED_HOSTS" in body
    assert "host-approval" in body


@pytest.mark.asyncio
async def test_the_supervisor_answers_json_under_the_api_prefix(tmp_path, monkeypatch):
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        response = await client.get(
            "/api/system/status", headers={"Host": FOREIGN_HOST_HEADER}
        )
        payload = await response.json()
    finally:
        await client.close()

    assert response.status == 421
    assert payload["code"] == "host_not_allowed"
    assert payload["host"] == FOREIGN_HOST


@pytest.mark.asyncio
async def test_the_root_api_path_answers_json_under_a_base_url_too(
    tmp_path, monkeypatch, fresh_state
):
    """A proxy that strips the install's base_url prefix leaves the API at
    the root, and the refusal a root API request gets is the API's own JSON
    with the reason code, at the front listener and at the backend, exactly
    as under the prefix."""
    client = await _supervisor_client(
        tmp_path, monkeypatch, "general:\n  base_url: /bazarr\nauth: {}\n"
    )
    try:
        at_root = await client.get(
            "/api/system/status", headers={"Host": FOREIGN_HOST_HEADER}
        )
        root_body = await at_root.text()
        under_base = await client.get(
            "/bazarr/api/system/status", headers={"Host": FOREIGN_HOST_HEADER}
        )
        base_body = await under_base.text()
    finally:
        await client.close()

    assert at_root.status == 421
    assert at_root.content_type == "application/json"
    assert json.loads(root_body)["code"] == "host_not_allowed"
    assert under_base.status == 421
    assert under_base.content_type == "application/json"
    assert json.loads(base_body)["code"] == "host_not_allowed"

    # The backend's own gate refuses the same root path the same way, because
    # the prefix-stripping proxy sits in front of it too.
    backend_client = _app_with_check(_config(base_url="/bazarr")).test_client()
    root = backend_client.get(
        "/api/system/status", headers={"Host": FOREIGN_HOST_HEADER}
    )
    prefixed = backend_client.get(
        "/bazarr/api/system/status", headers={"Host": FOREIGN_HOST_HEADER}
    )

    assert root.status_code == 421
    assert root.content_type == "application/json"
    assert json.loads(root.get_data(as_text=True))["code"] == "host_not_allowed"
    assert prefixed.status_code == 421
    assert prefixed.content_type == "application/json"
    assert json.loads(prefixed.get_data(as_text=True))["code"] == "host_not_allowed"


@pytest.mark.asyncio
async def test_the_supervisor_proxies_a_recognized_host(tmp_path, monkeypatch):
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        response = await client.get("/", headers={"Host": "127.0.0.1:6767"})
        body = await response.text()
    finally:
        await client.close()

    assert response.status == 200
    assert body == "proxied"


@pytest.mark.asyncio
async def test_only_the_approval_submission_is_exempt_at_the_front_listener(
    tmp_path, monkeypatch
):
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        posted = await client.post(
            "/host-approval", headers={"Host": FOREIGN_HOST_HEADER}
        )
        assert posted.status == 200
        assert await posted.text() == "proxied"

        for method in ("get", "head"):
            response = await getattr(client, method)(
                "/host-approval", headers={"Host": FOREIGN_HOST_HEADER}
            )
            body = await response.text()
            assert response.status == 421
            assert "proxied" not in body
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_the_supervisor_picks_up_an_allowed_host_saved_by_the_backend(
    tmp_path, monkeypatch
):
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        refused = await client.get("/", headers={"Host": "proxy.example.com:6767"})
        assert refused.status == 421

        _write_supervisor_config(
            tmp_path, "general:\n  allowed_hosts:\n  - proxy.example.com\nauth: {}\n"
        )

        response = await client.get("/", headers={"Host": "proxy.example.com:6767"})
        body = await response.text()
    finally:
        await client.close()

    assert response.status == 200
    assert body == "proxied"


@pytest.mark.asyncio
async def test_the_supervisor_reads_a_scalar_allowed_host_hand_edit(
    tmp_path, monkeypatch
):
    """The same hand edit the backend accepts: one hostname without the list
    syntax still answers that hostname."""
    client = await _supervisor_client(
        tmp_path,
        monkeypatch,
        "general:\n  allowed_hosts: proxy.example.com\nauth: {}\n",
    )
    try:
        refused = await client.get("/", headers={"Host": "other.example.com:6767"})
        admitted = await client.get("/", headers={"Host": "proxy.example.com:6767"})
        body = await admitted.text()
    finally:
        await client.close()

    assert refused.status == 421
    assert admitted.status == 200
    assert body == "proxied"


@pytest.mark.asyncio
async def test_the_supervisor_judges_both_hostnames_of_a_forwarded_request(
    tmp_path, monkeypatch
):
    """Under a trusted-proxy peer (host networking, the loopback default), a
    forwarded hostname is believed and both hostnames have to pass."""
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        # The test client's peer is loopback, which the absent setting's
        # default names, so the forwarded host is believed.
        refused = await client.get(
            "/",
            headers={
                "Host": "localhost:6767",
                "X-Forwarded-Host": "attacker.example.com",
            },
        )
        refused_other = await client.get(
            "/",
            headers={
                "Host": "attacker.example.com:6767",
                "X-Forwarded-Host": "bazarr.local",
            },
        )
        admitted = await client.get(
            "/",
            headers={"Host": "localhost:6767", "X-Forwarded-Host": "bazarr.local:6767"},
        )
        body = await admitted.text()
    finally:
        await client.close()

    assert refused.status == 421
    assert refused_other.status == 421
    assert admitted.status == 200
    assert body == "proxied"


@pytest.mark.asyncio
async def test_a_configured_trusted_proxy_outside_the_loopback_default_reaches_the_front_listener(
    tmp_path, monkeypatch
):
    """The middleware the front listener runs reads general.trusted_proxy
    the way the backend's forwarded-header middleware does, and the check
    runs over the peer the request actually came from: an operator who
    names an outer proxy that is not the loopback default expects the
    forwarded hostname to be believed from that one address and from no
    other. From the configured peer both hostnames of a forwarded request
    are judged and the forwarded one can refuse it, and from any other peer
    the forwarded header is not believed at all."""
    client = await _supervisor_client(
        tmp_path, monkeypatch, "general:\n  trusted_proxy: 127.0.0.2\nauth: {}\n"
    )
    try:
        # The test client's peer is 127.0.0.1, which the configured setting
        # does not name: the forwarded hostname is not believed, and a
        # request whose own hostname passes is answered however its
        # forwarded header reads.
        admitted = await client.get(
            "/",
            headers={
                "Host": "localhost:6767",
                "X-Forwarded-Host": "attacker.example.com",
            },
        )
        admitted_body = await admitted.text()

        # From the configured peer the forwarded hostname is believed: both
        # hostnames are judged, the forwarded one that fails names the
        # refusal, and a request both of them pass is proxied.
        async def sent_from_the_configured_peer(host, forwarded):
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", client.server.port, local_addr=("127.0.0.2", 0)
            )
            writer.write(
                f"GET / HTTP/1.0\r\nHost: {host}\r\n"
                f"X-Forwarded-Host: {forwarded}\r\n\r\n".encode()
            )
            await writer.drain()
            raw = await reader.read()
            writer.close()
            return raw

        refused_forwarded = await sent_from_the_configured_peer(
            "localhost:6767", "attacker.example.com"
        )
        refused_sent = await sent_from_the_configured_peer(
            "attacker.example.com:6767", "bazarr.local"
        )
        admitted_forwarded = await sent_from_the_configured_peer(
            "localhost:6767", "bazarr.local:6767"
        )
    finally:
        await client.close()

    assert admitted.status == 200
    assert admitted_body == "proxied"
    for raw in (refused_forwarded, refused_sent):
        assert b"421" in raw.split(b"\r\n", 1)[0]
        assert b"attacker.example.com" in raw
        assert b"proxied" not in raw
    assert b"200" in admitted_forwarded.split(b"\r\n", 1)[0]
    assert b"proxied" in admitted_forwarded


@pytest.mark.asyncio
async def test_a_base_url_without_a_leading_slash_still_starts_the_front_listener(
    tmp_path, monkeypatch
):
    """The base is normalized the way the route code does it, so a hand-typed
    baseUrl does not take the whole listener down at startup."""
    client = await _supervisor_client(
        tmp_path, monkeypatch, "general:\n  base_url: bazarr\nauth: {}\n"
    )
    try:
        refused = await client.get("/", headers={"Host": FOREIGN_HOST_HEADER})
        at_base = await client.post(
            "/bazarr/host-approval", headers={"Host": FOREIGN_HOST_HEADER}
        )
        at_root = await client.post(
            "/host-approval", headers={"Host": FOREIGN_HOST_HEADER}
        )
    finally:
        await client.close()

    assert refused.status == 421
    assert at_base.status == 200
    assert at_root.status == 200


@pytest.mark.asyncio
async def test_the_front_listener_refuses_a_request_with_no_host_header(
    tmp_path, monkeypatch
):
    """The Host header itself is what the front listener judges: the web
    library's fallback to the socket address would admit a request that
    carried no hostname, and the rule refuses it at this layer too."""
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", client.server.port)
        writer.write(b"GET / HTTP/1.0\r\n\r\n")
        await writer.drain()
        raw = await reader.read()
        writer.close()
    finally:
        await client.close()

    status_line = raw.split(b"\r\n", 1)[0]
    body = raw.decode("utf-8", "replace")
    assert b"421" in status_line
    assert "carried no hostname" in body
    assert "proxied" not in body


@pytest.mark.asyncio
async def test_the_supervisor_reports_its_refusals_to_the_backend(
    tmp_path, monkeypatch
):
    """A refusal the front listener answers reaches the backend's record and
    its console code: at most one report per hostname per hour, carrying this
    supervisor's token, and only its own acknowledgement counts."""
    reports = []

    async def notice(request):
        reports.append(
            (request.headers.get("X-Bazarr-Supervisor-Token"), await request.post())
        )
        return web.Response(
            status=204, headers={supervisor.TOKEN_HEADER: "the-supervisor-token"}
        )

    backend_app = web.Application()
    backend_app.router.add_route("POST", "/_supervisor/host_refusal", notice)
    backend = TestClient(TestServer(backend_app))
    await backend.start_server()
    try:
        monkeypatch.setattr(supervisor, "BACKEND_PORT", backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        client = await _supervisor_client(tmp_path, monkeypatch)
        try:
            await client.get("/", headers={"Host": FOREIGN_HOST_HEADER})
            for _ in range(100):
                if reports:
                    break
                await asyncio.sleep(0.01)
            assert len(reports) == 1
            assert reports[0][0] == "the-supervisor-token"
            assert reports[0][1]["host"] == FOREIGN_HOST
            # Every report also carries the newest refused names with the
            # console's recency stamps, this one the only so far.
            assert reports[0][1]["recent"] == FOREIGN_HOST

            # The same hostname within the hour reports nothing more.
            reports.clear()
            await client.get("/", headers={"Host": FOREIGN_HOST_HEADER})
            for _ in range(20):
                if reports:
                    raise AssertionError("the same hostname reported twice")
                await asyncio.sleep(0.01)
        finally:
            await client.close()
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_the_supervisor_bounds_its_refusal_lines(tmp_path, monkeypatch):
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        for index in range(30):
            response = await client.get("/", headers={"Host": f"h{index}.example.com"})
            assert response.status == 421
    finally:
        await client.close()

    assert len(lines) <= 21


@pytest.mark.asyncio
async def test_every_refused_host_is_reported_even_past_the_line_ceiling(
    tmp_path, monkeypatch
):
    """The report pace is not the line pace: past the hour's ceiling of 20
    refusal lines, every hostname still reaches the backend, which then owns
    the record, the health page and the console code. This console writes no
    refusal line at all while the backend answers."""
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)

    async def notice(request):
        reports.append((await request.post())["host"])
        return web.Response(
            status=204, headers={supervisor.TOKEN_HEADER: "the-supervisor-token"}
        )

    reports = []
    backend_app = web.Application()
    backend_app.router.add_route("POST", "/_supervisor/host_refusal", notice)
    backend = TestClient(TestServer(backend_app))
    await backend.start_server()
    try:
        monkeypatch.setattr(supervisor, "BACKEND_PORT", backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        client = await _supervisor_client(tmp_path, monkeypatch)
        try:
            for index in range(30):
                response = await client.get(
                    "/", headers={"Host": f"h{index}.example.com"}
                )
                assert response.status == 421
            for _ in range(500):
                if len(reports) >= 30:
                    break
                await asyncio.sleep(0.01)
            assert sorted(reports) == sorted(
                f"h{index}.example.com" for index in range(30)
            )
            assert lines == []
        finally:
            await client.close()
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_the_backends_record_reflects_the_newest_refusals_of_a_burst(
    tmp_path, monkeypatch
):
    """A burst of more distinct hosts than the record's bound, against a live
    backend, spends the hour's reporting bound: the newest names wait out the
    hour while the backend's record holds older ones, and a repeated refusal
    of a host the console already told is skipped by its reports, so its
    recency never refreshes there. Every report carries the newest bounded
    refused set with the console's own recency stamps, and the record takes
    the newer stamp per host: once the hour rolls and the waiting reports go
    out, the record holds the newest names, with the repeat refusal's
    refreshed recency."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        answer = deliver(form)
        headers = answer[2] if len(answer) > 2 else {}
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    live_backend = TestClient(TestServer(backend))
    await live_backend.start_server()
    try:
        monkeypatch.setattr(supervisor, "BACKEND_PORT", live_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        client = await _supervisor_client(tmp_path, monkeypatch)
        try:
            reporter = supervisor._active_reporter
            monkeypatch.setattr(reporter, "_now", lambda: clock[0])
            monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

            # The burst: each report is let to land before the next refusal,
            # so the hour's reporting bound is spent in order and the newest
            # names are the ones left waiting.
            for index in range(60):
                response = await client.get(
                    "/", headers={"Host": f"h{index}.example.com"}
                )
                assert response.status == 421
                if index < supervisor.REPORTS_PER_HOUR:
                    for _ in range(2000):
                        if f"h{index}.example.com" not in reporter.pending_reports():
                            break
                        clock[0] += 0.01
                        await asyncio.sleep(0.005)
            waiting = [f"h{index}.example.com" for index in range(50, 60)]
            assert reporter.pending_reports() == waiting

            # A repeated refusal of a host the backend was told within the
            # hour is skipped by its reports; its recency refreshes only in
            # the set the waiting reports carry.
            clock[0] += 10
            response = await client.get("/", headers={"Host": "h1.example.com"})
            assert response.status == 421
            assert reporter.pending_reports() == waiting

            # The hour rolls, and a later refusal wakes the delivery worker:
            # the waiting reports go out before its own, and each carries the
            # newest refused names with the console's stamps.
            clock[0] += 3601
            response = await client.get("/", headers={"Host": "after.example.com"})
            assert response.status == 421
            for _ in range(6000):
                if not reporter.pending_reports():
                    break
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            assert reporter.pending_reports() == []
        finally:
            await client.close()
    finally:
        await live_backend.close()

    recorded = recorder.recent(86400)
    assert "h1.example.com" in recorded
    assert sorted(recorded) == sorted(
        [f"h{index}.example.com" for index in range(12, 60)]
        + ["h1.example.com", "after.example.com"]
    )
    # The repeat's refreshed recency: the record ranks it ahead of a name
    # the burst reported long after its own first report.
    assert recorded.index("h1.example.com") < recorded.index("h49.example.com")


@pytest.mark.asyncio
async def test_refusals_while_the_backend_is_down_are_named_here_and_reported_when_it_answers(
    tmp_path, monkeypatch
):
    """While the backend cannot be told, this console is the only place a
    refused hostname is named; the report waits for the backend to answer and
    arrives then, so the health page and the console code catch up. Nothing
    schedules the delivery by hand: the worker's own timer finds the backend
    answering again."""
    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        await client.get("/", headers={"Host": FOREIGN_HOST_HEADER})
        assert lines == [
            f"Refused a request for an unrecognized host: {FOREIGN_HOST}. Allow it under "
            f"general.allowed_hosts in config.yaml, or set "
            f"{supervisor.host_policy.ALLOWED_HOSTS_ENV}."
        ]
        reporter = supervisor._active_reporter
        assert reporter.pending_reports() == [FOREIGN_HOST]

        async def notice(request):
            reports.append(
                (request.headers.get("X-Bazarr-Supervisor-Token"), await request.post())
            )
            return web.Response(
                status=204, headers={supervisor.TOKEN_HEADER: "the-supervisor-token"}
            )

        reports = []
        backend_app = web.Application()
        backend_app.router.add_route("POST", "/_supervisor/host_refusal", notice)
        backend = TestClient(TestServer(backend_app))
        await backend.start_server()
        try:
            monkeypatch.setattr(supervisor, "BACKEND_PORT", backend.server.port)
            monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
            for _ in range(100):
                if reports:
                    break
                await asyncio.sleep(0.01)
            assert len(reports) == 1
            assert reports[0][0] == "the-supervisor-token"
            assert reports[0][1]["host"] == FOREIGN_HOST
            # The console named the hostname while the backend was down, so
            # the report carries the time of that line and the backend writes
            # no second one for it.
            assert float(reports[0][1]["logged"]) > 0
            # The worker clears the pending set once it has read the answer,
            # not when the handler records it, so wait for its own clock.
            for _ in range(200):
                if not reporter.pending_reports():
                    break
                await asyncio.sleep(0.01)
            assert reporter.pending_reports() == []
            # The delivery worked, so this console needs no second line.
            assert len(lines) == 1
        finally:
            await backend.close()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_a_report_the_backend_did_not_take_is_held_and_retried(
    tmp_path, monkeypatch
):
    """A backend that answers 500 has not taken the report: it stays pending
    and the worker tries it again on its own timer, with no further request
    and no call from anywhere, instead of waiting an hour for the next
    refusal. Until it lands, this console names the hostname."""
    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    attempts = {"count": 0}

    async def notice(request):
        await request.post()
        attempts["count"] += 1
        if attempts["count"] == 1:
            return web.Response(status=500)
        return web.Response(
            status=204, headers={supervisor.TOKEN_HEADER: "the-supervisor-token"}
        )

    backend_app = web.Application()
    backend_app.router.add_route("POST", "/_supervisor/host_refusal", notice)
    backend = TestClient(TestServer(backend_app))
    await backend.start_server()
    try:
        monkeypatch.setattr(supervisor, "BACKEND_PORT", backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        client = await _supervisor_client(tmp_path, monkeypatch)
        try:
            await client.get("/", headers={"Host": FOREIGN_HOST_HEADER})
            for _ in range(100):
                if attempts["count"]:
                    break
                await asyncio.sleep(0.01)
            reporter = supervisor._active_reporter
            assert reporter.pending_reports() == [FOREIGN_HOST]
            # The failed delivery is named on this console, within its
            # bounds, once the worker has read the answer that failed it.
            for _ in range(200):
                if lines:
                    break
                await asyncio.sleep(0.01)
            assert lines == [
                f"Refused a request for an unrecognized host: {FOREIGN_HOST}. Allow it "
                f"under general.allowed_hosts in config.yaml, or set "
                f"{supervisor.host_policy.ALLOWED_HOSTS_ENV}."
            ]

            # The retry is the worker's own: nothing was asked of the
            # backend in between, and no manual call schedules it.
            for _ in range(200):
                if attempts["count"] >= 2:
                    break
                await asyncio.sleep(0.01)
            assert attempts["count"] == 2
            # The acknowledged retry is recorded once the worker has read
            # the answer, so the pending set empties on the worker's clock.
            for _ in range(200):
                if not reporter.pending_reports():
                    break
                await asyncio.sleep(0.01)
            assert reporter.pending_reports() == []
            # And within the hour, a repeat refusal asks for nothing more.
            await client.get("/", headers={"Host": FOREIGN_HOST_HEADER})
            await asyncio.sleep(0.05)
            assert attempts["count"] == 2
        finally:
            await client.close()
    finally:
        await backend.close()


def test_the_report_cooldown_survives_a_burst_of_other_names():
    """However many hostnames are acknowledged around it, a hostname told
    within the hour is not told again: the cooldown is kept by time alone,
    never by a count, so no roll of other names makes it due again."""
    clock = [0]
    reporter = supervisor._RefusalReporter(
        "/_supervisor/host_refusal", now=lambda: clock[0]
    )

    assert reporter.report_due("first.example.com") is True
    reporter.report_sent("first.example.com")

    for index in range(120):
        assert reporter.report_due(f"h{index}.example.com") is True
        reporter.report_sent(f"h{index}.example.com")

    assert reporter.report_due("first.example.com") is False

    clock[0] = 3601
    assert reporter.report_due("first.example.com") is True


def test_the_report_cooldown_does_not_outlive_the_backend():
    """The backend's refusal record lives in its memory, so a backend that
    was restarted knows none of the hostnames the old one acknowledged:
    readiness clears the cooldown stamps with the rest, and the next refusal
    of such a hostname is reported to the new backend, whose status page
    would otherwise name none of them for up to an hour."""
    clock = [0]
    reporter = supervisor._RefusalReporter(
        "/_supervisor/host_refusal", now=lambda: clock[0]
    )

    assert reporter.report_due("restarted.example.com") is True
    assert reporter.take_due_report() == "restarted.example.com"
    reporter.report_sent("restarted.example.com")
    # The same backend has the hostname, so a repeat reports nothing.
    assert reporter.report_due("restarted.example.com") is False

    # The backend restarts and answers again.
    reporter.ready_to_deliver()
    assert reporter.report_due("restarted.example.com") is True
    assert reporter.take_due_report() == "restarted.example.com"


def test_a_host_refused_again_while_waiting_is_not_evicted():
    """A hostname refused again while its report is still waiting is the
    newest news about it, so it moves to the end of the pending queue: the
    eviction drops the oldest waiting, and a frequently refused hostname is
    not pushed out by names that arrived after its last refusal."""
    clock = [0]
    reporter = supervisor._RefusalReporter(
        "/_supervisor/host_refusal", now=lambda: clock[0]
    )

    assert reporter.report_due("often.example.com") is True
    for index in range(supervisor.host_policy.REFUSED_HOSTS_LIMIT - 1):
        assert reporter.report_due(f"h{index}.example.com") is True
    assert len(reporter.pending_reports()) == supervisor.host_policy.REFUSED_HOSTS_LIMIT

    # Refused again while still waiting, and one more name arrives after it.
    assert reporter.report_due("often.example.com") is False
    clock[0] = 10
    assert reporter.report_due("newest.example.com") is True

    pending = reporter.pending_reports()
    assert len(pending) == supervisor.host_policy.REFUSED_HOSTS_LIMIT
    assert "h0.example.com" not in pending
    assert pending[-2:] == ["often.example.com", "newest.example.com"]


def test_the_report_pace_is_bounded_globally_too():
    """The once-an-hour pace of each hostname has a global ceiling as well:
    at most the refused-hosts limit of acknowledged reports an hour in
    total, the same bound the backend's refused-host record holds, so a
    long roll of distinct hostnames cannot become a long roll of requests.
    A report the backend does not acknowledge does not count against it, so
    a failing backend cannot spend the hour instead of the recovery. The
    rest stay pending and go out as the hour rolls over."""
    clock = [0]
    reporter = supervisor._RefusalReporter(
        "/_supervisor/host_refusal", now=lambda: clock[0]
    )

    # Ten hostnames are told inside the hour, and fifty more queue behind
    # them for the same hour.
    for index in range(10):
        assert reporter.report_due(f"told{index}.example.com") is True
        assert reporter.take_due_report() == f"told{index}.example.com"
        reporter.report_sent(f"told{index}.example.com")
    for index in range(50):
        assert reporter.report_due(f"held{index}.example.com") is True

    delivered = []
    while True:
        host = reporter.take_due_report()
        if host is None:
            break
        reporter.report_sent(host)
        delivered.append(host)
    # The ten already told leave room for forty of the fifty waiting.
    assert len(delivered) == supervisor.REPORTS_PER_HOUR - 10
    # The rest are held, not dropped, and go out once the hour rolls over.
    clock[0] = 3601
    assert reporter.take_due_report() is not None


def test_a_crash_window_of_refused_connections_does_not_spend_the_delivery_bound(
    monkeypatch,
):
    """A backend that refuses every connection answers on the spot, so an
    hour's bound that counts attempts is spent by the crash window alone and
    the backend that recovers is told none of the fifty for up to an hour.
    The bound counts acknowledged reports only, and a failed delivery holds
    the next attempt back for a pace instead, so after readiness all fifty
    are delivered."""
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    clock = [0]
    reporter = supervisor._RefusalReporter(
        "/_supervisor/host_refusal", now=lambda: clock[0]
    )

    hosts = [f"h{index}.example.com" for index in range(supervisor.REPORTS_PER_HOUR)]
    for host in hosts:
        assert reporter.report_due(host) is True

    # The crash window: every connection is refused, one report at a time.
    attempted = []
    while True:
        host = reporter.take_due_report()
        if host is None:
            break
        attempted.append(host)
        reporter.report_failed(host)
    # A failed delivery holds the next attempt back for a pace, so the
    # window asks about one hostname and not fifty.
    assert attempted == hosts[:1]

    # The readiness poll finds the backend answering again.
    reporter.ready_to_deliver()

    delivered = []
    while True:
        host = reporter.take_due_report()
        if host is None:
            break
        delivered.append(host)
        reporter.report_sent(host)
    assert sorted(delivered) == sorted(hosts)


def test_failing_retries_do_not_count_as_suppressed_lines(monkeypatch):
    """One refusal is one line of news, and an hour of failing retries of
    its report is still one: the failure path asks the line pace without
    counting a held-back line as suppressed, so the summary never prints
    sixty suppressed lines for the one refusal."""
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    clock = [0]
    reporter = supervisor._RefusalReporter(
        "/_supervisor/host_refusal", now=lambda: clock[0]
    )

    assert reporter.note_line("held.example.com") is True
    assert reporter.report_due("held.example.com") is True
    assert reporter.take_due_report() == "held.example.com"
    reporter.report_failed("held.example.com")
    # The delivery is retried once a minute for the hour.
    for _ in range(59):
        clock[0] += 60
        reporter.report_failed("held.example.com")
    assert lines == []

    # Nothing was suppressed, so no summary is ever due.
    clock[0] = 3600
    reporter.take_summary()
    clock[0] = 7200
    assert reporter.take_summary() is None


def test_an_eviction_after_recovery_counts_no_refusal_the_outage_named(monkeypatch):
    """While the backend cannot be told, the refusal path counts each
    refusal itself, in the line it writes or in the window its held-back
    lines count into, so the notice it queues owes no count of its own.
    The backend answers again and a roll of newer names fills the pending
    queue past its bound: the eviction drops the notice, and the refusal it
    carried was counted already, so the eviction counts nothing into the
    window for it and the queue's bound loses no refusal to a count that
    names one twice."""
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    clock = [0]
    reporter = supervisor._RefusalReporter(
        "/_supervisor/host_refusal", now=lambda: clock[0]
    )

    # The backend cannot be told, so the refusal path counts the refusal
    # and queues its notice.
    monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
    assert reporter.note_line("early.example.com") is True
    assert reporter.report_due("early.example.com") is True

    # The backend answers again, and the roll of newer names evicts the
    # notice the outage counted.
    monkeypatch.setattr(supervisor, "BACKEND_PORT", 6767)
    for index in range(supervisor.host_policy.REFUSED_HOSTS_LIMIT):
        assert reporter.report_due(f"newer{index}.example.com") is True
    assert "early.example.com" not in reporter.pending_reports()

    # The eviction added nothing: the outage named the refusal once, and no
    # window counts it a second time.
    assert reporter._lines.hour_suppressed_window() is None
    assert reporter._lines.hour_line_hosts() == [("early.example.com", 0)]


def test_an_eviction_counts_no_refusal_a_failed_delivery_named(monkeypatch):
    """A delivery that fails leaves its hostname named nowhere else, so the
    failure names the refusal itself, in the line it writes or in the first
    failure the hour's cap holds back. A roll of newer names can evict the
    notice while its retry pace holds it back, and the eviction counts
    nothing for a refusal the failure already named: the console writes one
    line of news for the refusal and no window counts the same one a second
    time."""
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    clock = [0]
    reporter = supervisor._RefusalReporter(
        "/_supervisor/host_refusal", now=lambda: clock[0]
    )
    monkeypatch.setattr(supervisor, "BACKEND_PORT", 6767)

    # The backend answers, and the notice's delivery fails: the failure
    # names the refusal, the news the notice carried.
    assert reporter.report_due("flaky.example.com") is True
    assert reporter.take_due_report() == "flaky.example.com"
    reporter.report_failed("flaky.example.com")
    assert lines == [supervisor._refusal_line_text("flaky.example.com")]

    # The roll of newer names fills the queue past its bound and evicts the
    # notice whose refusal the failure named.
    for index in range(supervisor.host_policy.REFUSED_HOSTS_LIMIT):
        assert reporter.report_due(f"newer{index}.example.com") is True
    assert "flaky.example.com" not in reporter.pending_reports()

    # The eviction added nothing: the failure named the refusal once, and no
    # window counts it a second time.
    assert reporter._lines.hour_suppressed_window() is None
    assert lines == [supervisor._refusal_line_text("flaky.example.com")]


@pytest.mark.asyncio
async def test_only_an_acknowledged_report_counts_as_delivered(tmp_path, monkeypatch):
    """The report counts as delivered only on the answer this backend gives:
    the success status carrying this supervisor's token. A refusal and a
    redirect alike leave the hostname pending, and the delivery call does not
    follow the redirect, so the page it points at is never asked."""
    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    answers = {"status": 403, "headers": {}}
    visits = []

    async def notice(request):
        await request.post()
        visits.append("notice")
        return web.Response(status=answers["status"], headers=answers["headers"])

    async def elsewhere(request):
        visits.append("elsewhere")
        return web.Response(status=204)

    backend_app = web.Application()
    backend_app.router.add_route("POST", "/_supervisor/host_refusal", notice)
    backend_app.router.add_route("GET", "/shell", elsewhere)
    backend = TestClient(TestServer(backend_app))
    await backend.start_server()
    try:
        monkeypatch.setattr(supervisor, "BACKEND_PORT", backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        client = await _supervisor_client(tmp_path, monkeypatch)
        try:
            await client.get("/", headers={"Host": FOREIGN_HOST_HEADER})
            reporter = supervisor._active_reporter

            # A 403 is not an acknowledgement: the hostname stays pending and
            # is tried again.
            for _ in range(200):
                if visits.count("notice") >= 2:
                    break
                await asyncio.sleep(0.01)
            assert reporter.pending_reports() == [FOREIGN_HOST]

            # Nor is a redirect one, and it is not followed.
            answers.update(status=302, headers={"Location": "/shell"})
            for _ in range(200):
                if visits.count("notice") >= 3:
                    break
                await asyncio.sleep(0.01)
            assert "elsewhere" not in visits
            assert reporter.pending_reports() == [FOREIGN_HOST]

            # The one answer that counts: the success status carrying this
            # supervisor's token.
            answers.update(
                status=204, headers={supervisor.TOKEN_HEADER: "the-supervisor-token"}
            )
            for _ in range(200):
                if not reporter.pending_reports():
                    break
                await asyncio.sleep(0.01)
            assert reporter.pending_reports() == []
        finally:
            await client.close()
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_the_supervisor_refusal_page_instructs_two_entries_and_a_valid_environment_value(
    tmp_path, monkeypatch
):
    """A request that carried two refused hostnames is allowed as two
    entries, and the supervisor's refusal page says so: the composite
    display string names the arrival, never the allowlist, because an
    entry that reads first.example.com (and its forwarded hostname
    second.example.com) matches neither hostname. The page names each
    hostname as its own entry, gives the one environment value that
    carries both, and says the approval code approves one hostname per
    submission, with the form below carrying the first."""
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        response = await client.get(
            "/",
            headers={
                "Host": "first.example.com:6767",
                "X-Forwarded-Host": "second.example.com",
            },
        )
        body = await response.text()
    finally:
        await client.close()

    assert response.status == 421
    assert "first.example.com" in body
    assert "second.example.com" in body
    assert "forwarded hostname" in body
    # The arrival sentence keeps the composite name, and the instructions
    # below it allow the two hostnames as the two entries they are.
    assert (
        "add <code>first.example.com</code> and <code>second.example.com</code>" in body
    )
    assert (
        f"{supervisor.host_policy.ALLOWED_HOSTS_ENV}"
        "=first.example.com,second.example.com"
    ) in body
    assert "one hostname per submission" in body
    # The form names the first one, which is the one to allow.
    assert 'value="first.example.com"' in body
    assert "add <code>first.example.com (and" not in body


@pytest.mark.asyncio
async def test_a_request_with_two_refused_hostnames_reports_both(tmp_path, monkeypatch):
    """Both hostnames a forwarded request carried are told to the backend,
    each within its own pace, so the health page and the console code can
    name either one."""
    reports = []

    async def notice(request):
        reports.append((await request.post())["host"])
        return web.Response(
            status=204, headers={supervisor.TOKEN_HEADER: "the-supervisor-token"}
        )

    backend_app = web.Application()
    backend_app.router.add_route("POST", "/_supervisor/host_refusal", notice)
    backend = TestClient(TestServer(backend_app))
    await backend.start_server()
    try:
        monkeypatch.setattr(supervisor, "BACKEND_PORT", backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        client = await _supervisor_client(tmp_path, monkeypatch)
        try:
            # The test client's peer is loopback, which the absent setting's
            # default names, so the forwarded host is believed.
            await client.get(
                "/",
                headers={
                    "Host": "first.example.com:6767",
                    "X-Forwarded-Host": "second.example.com",
                },
            )
            for _ in range(200):
                if len(reports) >= 2:
                    break
                await asyncio.sleep(0.01)
            assert sorted(reports) == ["first.example.com", "second.example.com"]
        finally:
            await client.close()
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_the_front_listener_names_one_hostname_once_when_host_and_forwarded_match(
    tmp_path, monkeypatch
):
    """Host and forwarded hostname that are the same name, modulo a port or
    case, are one refusal at this layer too: the page names it once and one
    report is queued."""
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        response = await client.get(
            "/",
            headers={
                "Host": "same.example.com:6767",
                "X-Forwarded-Host": "SAME.example.com:443",
            },
        )
        body = await response.text()
    finally:
        await client.close()

    assert response.status == 421
    assert "same.example.com" in body
    assert "forwarded hostname" not in body
    assert supervisor._active_reporter.pending_reports() == ["same.example.com"]


@pytest.mark.asyncio
async def test_a_thousand_refusals_while_the_backend_is_down_stay_bounded(
    tmp_path, monkeypatch
):
    """The pending reports and the delivery are bounded: a long roll of
    distinct hostnames against a backend that cannot be told leaves at most
    the refused-hosts limit of them waiting, the worker sends one report at
    a time, and once the backend answers it is told about all of them within
    the pace, with no request and no manual call in between."""
    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        for index in range(1000):
            response = await client.get("/", headers={"Host": f"h{index}.example.com"})
            assert response.status == 421
        reporter = supervisor._active_reporter
        pending = reporter.pending_reports()
        assert len(pending) == supervisor.host_policy.REFUSED_HOSTS_LIMIT
        # The eviction drops the oldest waiting entries and keeps the newest:
        # of the thousand refused names the last fifty survive, and the first
        # of them is the nine-hundred-fiftieth.
        assert pending[0] == "h950.example.com"

        in_flight = {"now": 0, "peak": 0}
        reports = []

        async def notice(request):
            in_flight["now"] += 1
            in_flight["peak"] = max(in_flight["peak"], in_flight["now"])
            try:
                reports.append((await request.post())["host"])
                return web.Response(
                    status=204,
                    headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
                )
            finally:
                in_flight["now"] -= 1

        backend_app = web.Application()
        backend_app.router.add_route("POST", "/_supervisor/host_refusal", notice)
        backend = TestClient(TestServer(backend_app))
        await backend.start_server()
        try:
            monkeypatch.setattr(supervisor, "BACKEND_PORT", backend.server.port)
            monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
            for _ in range(4000):
                if len(reports) >= supervisor.host_policy.REFUSED_HOSTS_LIMIT:
                    break
                await asyncio.sleep(0.01)
            for _ in range(500):
                if not reporter.pending_reports():
                    break
                await asyncio.sleep(0.01)
        finally:
            await backend.close()
        assert len(reports) == supervisor.host_policy.REFUSED_HOSTS_LIMIT
        assert in_flight["peak"] <= 1
        assert reporter.pending_reports() == []
        assert len(lines) <= 21
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_the_console_and_the_backend_share_the_refusal_log_budget(
    tmp_path, monkeypatch, fresh_state, root_log
):
    """An outage is named on this console under the hour's line cap, and once
    the backend answers, the reports arrive and the backend owns the lines: a
    hostname this console already spent a line on, or held back under its
    cap, is not named a second time, so the two paths together stay within
    the hour's cap and the one line past it."""
    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    config = _config()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        # The outage: this console is the only place a refusal is named.
        for index in range(25):
            response = await client.get(
                "/", headers={"Host": f"down{index}.example.com"}
            )
            assert response.status == 421
        assert len(lines) == supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR

        async def notice(request):
            form = await request.post()
            logged = form.get("logged")
            fresh_state.record_refusal(
                form["host"], config=config, line_at=float(logged) if logged else None
            )
            return web.Response(
                status=204, headers={supervisor.TOKEN_HEADER: "the-supervisor-token"}
            )

        backend_app = web.Application()
        backend_app.router.add_route("POST", "/_supervisor/host_refusal", notice)
        backend = TestClient(TestServer(backend_app))
        await backend.start_server()
        try:
            monkeypatch.setattr(supervisor, "BACKEND_PORT", backend.server.port)
            monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
            reporter = supervisor._active_reporter
            for _ in range(4000):
                if not reporter.pending_reports():
                    break
                await asyncio.sleep(0.01)
            assert reporter.pending_reports() == []
        finally:
            await backend.close()

        backend_lines = [
            message for message in root_log.messages if "refused a request" in message
        ]
        assert len(lines) + len(backend_lines) <= (
            supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR + 1
        )
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_fresh_refusals_after_recovery_draw_on_the_merged_hour_budget(
    tmp_path, monkeypatch, fresh_state, root_log
):
    """The outage spends this console's hour line cap, and the recovery is
    told so: each report carries the times of the refusal lines the console
    spent within the hour, the backend folds the ones its hour still holds
    into its own, and a hostname refused for the first time after the
    recovery draws on the one merged budget rather than a fresh cap, so the
    lines of the two processes together stay within the hour's cap."""
    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    config = _config()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        # The outage: this console is the only place a refusal is named.
        for index in range(25):
            response = await client.get(
                "/", headers={"Host": f"down{index}.example.com"}
            )
            assert response.status == 421
        assert len(lines) == supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR

        async def notice(request):
            form = await request.post()
            logged = form.get("logged")
            hour_lines = form.get("hour_lines")
            carried = {"line_at": float(logged)} if logged else {}
            if hour_lines:
                carried["hour_lines"] = [
                    float(stamp) for stamp in hour_lines.split(",")
                ]
            fresh_state.record_refusal(form["host"], config=config, **carried)
            return web.Response(
                status=204, headers={supervisor.TOKEN_HEADER: "the-supervisor-token"}
            )

        backend_app = web.Application()
        backend_app.router.add_route("POST", "/_supervisor/host_refusal", notice)
        backend = TestClient(TestServer(backend_app))
        await backend.start_server()
        try:
            monkeypatch.setattr(supervisor, "BACKEND_PORT", backend.server.port)
            monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
            reporter = supervisor._active_reporter
            for _ in range(4000):
                if not reporter.pending_reports():
                    break
                await asyncio.sleep(0.01)
            assert reporter.pending_reports() == []

            # Fresh hostnames, refused for the first time while the backend
            # answers and within the same hour, name no console line of their
            # own: the backend owns their lines, out of the merged hour.
            for index in range(10):
                response = await client.get(
                    "/", headers={"Host": f"post{index}.example.com"}
                )
                assert response.status == 421
            for _ in range(4000):
                if not reporter.pending_reports():
                    break
                await asyncio.sleep(0.01)
            assert reporter.pending_reports() == []
        finally:
            await backend.close()

        backend_lines = [
            message for message in root_log.messages if "refused a request" in message
        ]
        assert len(lines) + len(backend_lines) <= (
            supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR + 1
        )
    finally:
        await client.close()


def test_a_repeated_recovery_rolls_the_merged_budget_at_the_lines_true_times(
    real_factory, root_log, monkeypatch
):
    """The report carries the times of the lines the console spent, not a
    count of them, so the backend's hour budget is the one the console's
    lines actually cover: a later outage replaces the console's lines as its
    hour rolls the old ones out, and the recovery within that rollover
    carries the fresh times, so the fresh hostnames of both recoveries name
    no line of their own while the console's lines hold, and the budget
    reopens only once those lines really run out."""
    from app import host_allowlist, host_policy
    from app.config import settings

    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "supervisor-token")
    clock = [0]
    monkeypatch.setattr(
        host_allowlist,
        "_refusals",
        host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0]),
    )
    client = real_factory.test_client()
    headers = {
        "Host": "127.0.0.1:6767",
        "X-Bazarr-Supervisor-Token": "supervisor-token",
    }

    def report(host, logged=None, spent_lines=()):
        data = {"host": host}
        if logged is not None:
            data["logged"] = repr(logged)
        if spent_lines:
            data["hour_lines"] = ",".join(repr(stamp) for stamp in spent_lines)
        return client.post("/_supervisor/host_refusal", headers=headers, data=data)

    cap = host_policy.REFUSAL_LOG_LINES_PER_HOUR

    # The first outage spent the hour's cap of lines within its hour, and
    # the first recovery lands inside that hour.
    first_lines = [60.0 + 30.0 * index for index in range(cap)]
    clock[0] = 1000
    assert (
        report(
            "down0.example.com", logged=first_lines[0], spent_lines=first_lines
        ).status_code
        == 204
    )
    assert report("post0.example.com").status_code == 204

    # A later outage, past the first hour: the console's lines have rolled
    # out of its hour, and it spent the cap again at fresh times, so the
    # second recovery carries those and not the first hour's count.
    second_lines = [4030.0 + 30.0 * index for index in range(cap)]
    clock[0] = 4600
    assert (
        report(
            "down20.example.com", logged=second_lines[0], spent_lines=second_lines
        ).status_code
        == 204
    )
    assert report("post1.example.com").status_code == 204

    # Both recoveries' fresh hostnames name no line: the budget the console
    # spent each hour covers them, wherever they were refused.
    refused = [
        message for message in root_log.messages if "refused a request" in message
    ]
    assert refused == []
    issues = host_allowlist.health_issues(settings)
    assert any("post0.example.com" in issue["issue"] for issue in issues)
    assert any("post1.example.com" in issue["issue"] for issue in issues)

    # Once the second hour's lines have really run out, the budget reopens
    # and a fresh hostname names its line after all.
    clock[0] = 8201
    assert report("post2.example.com").status_code == 204
    refused = [
        message for message in root_log.messages if "refused a request" in message
    ]
    assert len(refused) == 1
    assert "post2.example.com" in refused[0]


@pytest.mark.asyncio
async def test_the_console_and_the_backend_share_the_one_summary_window(
    tmp_path, monkeypatch, real_factory, root_log, caplog
):
    """An outage opens this console's suppressed window, and the first report
    the recovered backend acknowledges carries it over: the lines the
    backend holds back after the recovery join the same window, and the one
    summary the window owes is logged by the backend alone, so a rolling hour
    never carries a summary from each of the two layers for the one stream
    of refusals."""
    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    console_lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", console_lines.append)
    caplog.set_level(logging.INFO)
    from waitress.server import create_server

    from app import host_allowlist
    from app.app import waitress_server_options

    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    clock = [0]
    monkeypatch.setattr(
        host_allowlist,
        "_refusals",
        host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0]),
    )

    # The backend answers the reports over a real socket, the way the
    # supervisor sends them, with the real notice route.
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    server = create_server(
        real_factory,
        host="127.0.0.1",
        port=port,
        threads=4,
        **waitress_server_options(),
    )

    def serve():
        try:
            server.run()
        except OSError:
            pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        # Wait for the delivery worker to hand every report over, letting a
        # little time pass on the shared clock as the round trips run.
        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The outage: this console names the hour's cap of lines and holds
        # the rest back, which opens its suppressed window.
        for index in range(30):
            clock[0] = index
            response = await client.get(
                "/", headers={"Host": f"down{index}.example.com"}
            )
            assert response.status == 421
        named = [line for line in console_lines if line.startswith("Refused")]
        assert len(named) == supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR

        # The recovery: the reports arrive at the real notice route, and the
        # first one the backend acknowledges carries the console's window.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        await settle()
        clock[0] = 3000

        # Fresh hostnames, refused while the backend answers: the merged
        # budget is spent, so the backend holds their lines back into the
        # window it now holds.
        for index in range(5):
            response = await client.get(
                "/", headers={"Host": f"fresh{index}.example.com"}
            )
            assert response.status == 421
        await settle()

        # The window's hour runs: the console no longer holds one, so it
        # prints no summary, and the backend logs the one the combined
        # window owes.
        clock[0] = 3700
        response = await client.get("/", headers={"Host": "ripe.example.com"})
        assert response.status == 421
        await settle()

        # Past the whole recovery, the next hour's refusals are named or
        # held back within the budget the recovery left, and no second
        # summary of the first stream arrives.
        clock[0] = 7000
        response = await client.get("/", headers={"Host": "late.example.com"})
        assert response.status == 421
        await settle()

        console_summaries = [
            line for line in console_lines if line.startswith("Suppressed")
        ]
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(console_summaries) + len(backend_summaries) <= 1
        assert console_summaries == []
        assert len(backend_summaries) == 1
        assert "suppressed 15 host-refusal log lines" in backend_summaries[0]
    finally:
        await client.close()
        server.close()
        thread.join(timeout=10)


@pytest.mark.asyncio
async def test_a_retried_report_counts_its_carried_window_once(
    tmp_path, monkeypatch, root_log, caplog
):
    """A report the backend processes but whose answer is lost stays
    pending and is retried, and the retry carries the console's suppressed
    window again: the backend folds a window it has already counted
    nowhere, so the one summary the window owes when its hour runs counts
    the lines it holds once, and not once per delivery attempt."""
    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)
    from app import host_allowlist

    clock = [0]
    monkeypatch.setattr(
        host_allowlist,
        "_refusals",
        host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0]),
    )
    config = _config()
    client = await _supervisor_client(tmp_path, monkeypatch)
    reporter = supervisor._active_reporter
    monkeypatch.setattr(reporter, "_now", lambda: clock[0])
    monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])
    try:
        # The outage: this console spends the hour's cap of lines and holds
        # the rest back, which opens its suppressed window.
        for index in range(25):
            clock[0] = index
            response = await client.get(
                "/", headers={"Host": f"down{index}.example.com"}
            )
            assert response.status == 421
        named = [line for line in lines if line.startswith("Refused")]
        assert len(named) == supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR

        answers = {"lost": True}

        async def notice(request):
            form = await request.post()
            carried = {}
            logged = form.get("logged")
            if logged:
                carried["line_at"] = float(logged)
            hour_lines = form.get("hour_lines")
            if hour_lines:
                carried["hour_lines"] = [
                    float(stamp) for stamp in hour_lines.split(",")
                ]
            for field, parse in (
                ("suppressed", int),
                ("suppressed_since", float),
                ("mirrored", int),
                ("mirrored_since", float),
            ):
                if form.get(field):
                    carried[field] = parse(form[field])
            for field in ("suppressed_id", "mirrored_id"):
                if form.get(field):
                    carried[field] = form[field]
            # The backend takes the report in, and then its answer is lost.
            host_allowlist.record_refusal(form["host"], config=config, **carried)
            if answers["lost"]:
                answers["lost"] = False
                return web.Response(status=503)
            return web.Response(
                status=204, headers={supervisor.TOKEN_HEADER: "the-supervisor-token"}
            )

        backend_app = web.Application()
        backend_app.router.add_route("POST", "/_supervisor/host_refusal", notice)
        backend = TestClient(TestServer(backend_app))
        await backend.start_server()
        try:
            monkeypatch.setattr(supervisor, "BACKEND_PORT", backend.server.port)
            monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
            for _ in range(6000):
                if not reporter.pending_reports():
                    break
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            assert reporter.pending_reports() == []
        finally:
            await backend.close()

        # The window's hour runs: the backend holds it, folded once, so it
        # alone logs the one summary the window owes, counting it once
        # however many times the report that carried it was delivered.
        clock[0] = 3700
        host_allowlist.health_issues(config)
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert console_summaries == []
        assert len(backend_summaries) == 1
        assert "suppressed 5 host-refusal log lines" in backend_summaries[0]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_a_lost_acknowledgement_leaves_the_one_summary_with_the_backend(
    tmp_path, monkeypatch, root_log, caplog
):
    """An already-due window travels with a report the backend processes and
    summarizes before its answer is lost. The console keeps its copy in
    flight instead of folding it back into its own recorder, so a refusal
    before the retry succeeds emits nothing here, and the retry's
    acknowledgement names the window among the IDs the backend has
    completed, so the console discards its copy: the pair has logged the one
    summary the window owes, from the backend alone."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    answer = {"lost": True}
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        notice_route = deliver(form)
        if notice_route[1] != 204:
            return web.Response(status=503)
        if answer["lost"]:
            # The backend has taken the report in and logged the summary the
            # carried window owed; its answer is lost all the same.
            answer["lost"] = False
            return web.Response(status=503)
        delivered.append(form)
        _body, _status, headers = notice_route
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    losing_backend = TestClient(TestServer(backend))
    await losing_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        # The outage spends the hour's cap of lines and holds the rest back,
        # which opens the console's suppressed window.
        for index in range(25):
            clock[0] = index
            response = await client.get(
                "/", headers={"Host": f"down{index}.example.com"}
            )
            assert response.status == 421
        named = [line for line in lines if line.startswith("Refused")]
        assert len(named) == supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR

        # The window is already due when the first report carries it, and the
        # backend that takes the report in logs its summary before an answer
        # that never arrives.
        clock[0] = 3700
        monkeypatch.setattr(supervisor, "BACKEND_PORT", losing_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for _ in range(2000):
            if not answer["lost"]:
                break
            await asyncio.sleep(0.01)
        assert not answer["lost"]

        # A refusal before the retry succeeds names no summary here: the copy
        # the console kept never folds back into its own recorder, and the
        # sustained-outage case has not run, with the carry just begun.
        response = await client.get("/", headers={"Host": "between.example.com"})
        assert response.status == 421

        # The retry lands, and the pending refusal's report after it. The
        # retry's acknowledgement carries the IDs of the windows the backend
        # has completed, the one this report carried among them.
        for _ in range(6000):
            if not reporter.pending_reports():
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert reporter.pending_reports() == []

        # A later report carries no copy of the window: the console discarded
        # its copy when the acknowledgement named it completed.
        delivered.clear()
        clock[0] = 3701
        response = await client.get("/", headers={"Host": "witness.example.com"})
        assert response.status == 421
        for _ in range(6000):
            if delivered:
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert "suppressed" not in delivered[0]
        assert "suppressed_id" not in delivered[0]

        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert console_summaries == []
        assert len(backend_summaries) == 1
        assert "suppressed 5 host-refusal log lines" in backend_summaries[0]
    finally:
        await client.close()
        await losing_backend.close()


@pytest.mark.asyncio
async def test_a_prolonged_outage_after_a_lost_answer_keeps_the_one_summary_with_the_backend(
    tmp_path, monkeypatch, root_log, caplog
):
    """An already-due window travels with a report the backend processes and
    summarizes before its answer is lost, and the backend then stays
    unreachable past the window's hour. The console never emits the copy it
    kept, because the report reached the backend at the transport level and
    the backend may have logged the summary before its answer was lost, so
    a refusal arriving in the prolonged outage writes no summary here. The
    pair leaves the window to the acknowledgement protocol instead: the
    retry that reaches the recovered backend carries the copy, the backend
    folds a window it still counts nowhere, and the acknowledgement names
    the window among the IDs it has completed, so the console discards its
    copy: the pair has logged the one summary the window owes, from the
    backend alone."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    answer = {"lost": True}
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        if answer["lost"]:
            # The backend takes a moment of the shared clock to process the
            # report, after this console's carry began, and logs the
            # summary the carried window owed.
            clock[0] += 1
        notice_route = deliver(form)
        if notice_route[1] != 204:
            return web.Response(status=503)
        if answer["lost"]:
            # The backend has taken the report in and logged the summary the
            # carried window owed; its answer is lost all the same.
            answer["lost"] = False
            return web.Response(status=503)
        delivered.append(form)
        _body, _status, headers = notice_route
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    losing_backend = TestClient(TestServer(backend))
    await losing_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    recovered_backend = None
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        # The outage spends the hour's cap of lines and holds the rest back,
        # which opens the console's suppressed window.
        for index in range(25):
            clock[0] = index
            response = await client.get(
                "/", headers={"Host": f"down{index}.example.com"}
            )
            assert response.status == 421
        named = [line for line in lines if line.startswith("Refused")]
        assert len(named) == supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR

        # The window is already due when the first report carries it, and the
        # backend that takes the report in logs its summary before an answer
        # that never arrives.
        clock[0] = 3700
        monkeypatch.setattr(supervisor, "BACKEND_PORT", losing_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for _ in range(2000):
            if not answer["lost"]:
                break
            await asyncio.sleep(0.01)
        assert not answer["lost"]

        # The backend becomes unreachable, and the outage outlasts the
        # window's hour with no acknowledgement of any kind in between.
        await losing_backend.close()
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        clock[0] = 3700 + int(supervisor.host_policy.HOUR_SECONDS)

        # A refusal arrives in the prolonged outage: the console emits no
        # second summary for a window the report already reached the backend
        # with, whatever became of its answer, so the copy waits in flight
        # for the backend to answer again.
        response = await client.get("/", headers={"Host": "late.example.com"})
        assert response.status == 421
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert console_summaries == []

        # The backend recovers, and the retry reaches it: the report carries
        # the window again, the backend folds a window it still counts
        # nowhere, and the acknowledgement names its ID among the windows
        # the backend has completed, so the console discards its copy.
        recovered_backend = TestClient(TestServer(backend))
        await recovered_backend.start_server()
        monkeypatch.setattr(supervisor, "BACKEND_PORT", recovered_backend.server.port)
        for _ in range(2000):
            if delivered:
                break
            await asyncio.sleep(0.01)
        assert delivered
        for _ in range(6000):
            if not reporter.pending_reports():
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert reporter.pending_reports() == []

        # A later report carries no copy of the window: the console discarded
        # its copy when the acknowledgement named it completed.
        delivered.clear()
        clock[0] += 1
        response = await client.get("/", headers={"Host": "witness.example.com"})
        assert response.status == 421
        for _ in range(6000):
            if delivered:
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert "suppressed" not in delivered[0]
        assert "suppressed_id" not in delivered[0]

        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert console_summaries == []
        assert len(backend_summaries) == 1
        assert "suppressed 5 host-refusal log lines" in backend_summaries[0]
    finally:
        await client.close()
        if recovered_backend is not None:
            await recovered_backend.close()


@pytest.mark.asyncio
async def test_a_dropped_exchange_after_the_backend_logged_the_host_names_it_nowhere_else(
    tmp_path, monkeypatch, root_log, caplog
):
    """A report the backend takes in names its hostname there, in the one
    line the pair owes the refusal, and the exchange can fail after that
    without any answer reaching the console: the receipt the backend
    wrote before it processed the notice is what the console's failure
    path reads, so it names the hostname nowhere else, and the pair keeps
    the one line whichever channel the refusal reached first. The notice
    keeps its place as well, because the backend that took it in owes the
    acknowledgement the drop ate."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    answer = {"dropped": True}
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        notice_route = deliver(form)
        if notice_route[1] != 204:
            return web.Response(status=503)
        if answer["dropped"]:
            # The backend has taken the notice in and named the hostname, and
            # then the connection drops before any response byte leaves: the
            # acknowledgement this route built never reaches the wire.
            answer["dropped"] = False
            request.transport.close()
            return web.Response(
                status=204,
                headers={
                    supervisor.TOKEN_HEADER: "the-supervisor-token",
                    **notice_route[2],
                },
            )
        _body, _status, headers = notice_route
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    dropping_backend = TestClient(TestServer(backend))
    await dropping_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        # The backend answers, and the hostname is refused and its report
        # taken: the backend processes the notice, names the hostname in the
        # one line the pair owes it, and then drops the connection without
        # any response byte.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", dropping_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        response = await client.get("/", headers={"Host": "one.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if not answer["dropped"] and reporter._last_failure is not None:
                break
            await asyncio.sleep(0.01)
        assert not answer["dropped"]
        assert reporter._last_failure is not None

        # The combined channels name the refusal once: the backend's own log
        # holds the one line, and the console's failure path, reading the
        # receipt the backend wrote before it processed the notice, names
        # the hostname nowhere else.
        logged = [
            message for message in root_log.messages if "one.example.com" in message
        ]
        named = [line for line in lines if "one.example.com" in line]
        assert len(logged) == 1
        assert named == []
        assert reporter.pending_reports() == ["one.example.com"]
    finally:
        await client.close()
        await dropping_backend.close()


@pytest.mark.asyncio
async def test_a_retried_notice_names_its_refusal_nowhere_a_second_time_within_the_hour(
    tmp_path, monkeypatch, root_log, caplog
):
    """A delivery whose answer was lost is retried under the notice's own
    identity, and the reports of one notice are one refusal: the backend
    that took the notice in named the hostname in the hour's line, and the
    retry that follows within the hour names it nowhere again, no second
    line and no count beside the one the hour already spent. The retry's
    answer still reports the budget the hour holds now, so the console
    folds the pace the line set and the pair keeps the one name for the
    refusal, whichever of its channels carried it."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    losing = [True]
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        if losing[0]:
            # The backend has taken the notice in and named the hostname, and
            # the answer it built is lost on the way back.
            losing[0] = False
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        # The backend answers, and the hostname is refused and its report
        # taken: the backend names it in the hour's line, and the answer is
        # lost, so the console's failure path reads the outcome the backend
        # retained and names the hostname nowhere else.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        clock[0] = 100
        response = await client.get("/", headers={"Host": "within.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if delivered and reporter._last_failure is not None:
                break
            await asyncio.sleep(0.01)
        assert delivered
        assert reporter._last_failure is not None
        named = [
            message for message in root_log.messages if "within.example.com" in message
        ]
        assert len(named) == 1
        assert [line for line in lines if "within.example.com" in line] == []

        # The retry lands within the hour of the line the backend spent. It
        # is the same notice, so its refusal is accounted nowhere again,
        # while the answer still carries the budget the hour holds now.
        clock[0] = 101
        delivered.clear()
        for _ in range(2000):
            if delivered:
                break
            await asyncio.sleep(0.01)
        retried = [
            form for form in delivered if form.get("host") == "within.example.com"
        ]
        assert retried
        for _ in range(6000):
            if not reporter.pending_reports():
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert reporter.pending_reports() == []
        named = [
            message for message in root_log.messages if "within.example.com" in message
        ]
        assert len(named) == 1
        assert [line for line in lines if "within.example.com" in line] == []
        assert recorder.hour_suppressed_window() is None
        assert ("within.example.com", 100.0) in reporter._lines.hour_line_hosts()
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_retried_notice_names_its_refusal_nowhere_a_second_time_across_the_hour(
    tmp_path, monkeypatch, root_log, caplog
):
    """A notice whose answer was lost can be retried past the hour of the
    line that named its refusal: the identity holds the retry to the one
    accounting the first delivery completed, so the hour that rolled
    releases the hostname's pace to a fresh refusal and grants the retry
    nothing, and the one name the pair wrote is the one it keeps,
    whichever hour the retry reaches."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    losing = [True]
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        if losing[0]:
            # The backend has taken the notice in and named the hostname, and
            # the answer it built is lost on the way back.
            losing[0] = False
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        # The backend answers, and the hostname is refused and its report
        # taken: the backend names it in the hour's line, and the answer is
        # lost on the way back.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        clock[0] = 100
        response = await client.get("/", headers={"Host": "across.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if delivered and reporter._last_failure is not None:
                break
            await asyncio.sleep(0.01)
        assert delivered
        assert reporter._last_failure is not None
        named = [
            message for message in root_log.messages if "across.example.com" in message
        ]
        assert len(named) == 1
        assert [line for line in lines if "across.example.com" in line] == []

        # The retry lands past the hour of that line: the identity the notice
        # carries holds it to the one accounting, and the rolled hour grants
        # the retry neither a second line nor a count beside the one the
        # first hour spent.
        clock[0] = 3701
        delivered.clear()
        for _ in range(2000):
            if delivered:
                break
            await asyncio.sleep(0.01)
        retried = [
            form for form in delivered if form.get("host") == "across.example.com"
        ]
        assert retried
        for _ in range(6000):
            if not reporter.pending_reports():
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert reporter.pending_reports() == []
        named = [
            message for message in root_log.messages if "across.example.com" in message
        ]
        assert len(named) == 1
        assert [line for line in lines if "across.example.com" in line] == []
        assert recorder.hour_suppressed_window() is None
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_notice_retried_past_the_accounting_span_names_its_refusal_nowhere_again(
    tmp_path, monkeypatch, root_log, caplog
):
    """A notice the console never stops retrying is one refusal however
    far the retries run: the backend's accounting of the identity is
    held past the span a lost answer's carry runs on, because a pending
    notice can be retried far longer than that span, and the pair's
    reconciliation is bounded at a day rather than left to drift with
    the carry. The retry that reaches the backend past the accounting's
    own span therefore accounts the refusal nowhere again, and the one
    line the first delivery wrote stays the pair's only naming of it,
    whichever hour the retry reaches. The console whose deliveries keep
    failing reads the outcome the record kept and names the refusal
    nowhere either."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        _body, _status, _headers = deliver(form)
        # Every exchange is processed and every answer is lost, so the
        # notice stays waiting and its retries keep reaching the backend.
        delivered.append(form)
        return web.Response(status=503)

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    losing_backend = TestClient(TestServer(backend))
    await losing_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        # The hostname is refused and the first delivery reaches the
        # backend: it names the refusal in the hour's line and writes the
        # notice's outcome, and the answer is lost, so the notice stays
        # waiting and this console names the refusal nowhere.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", losing_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        clock[0] = 100
        response = await client.get("/", headers={"Host": "reconciled.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if delivered and reporter._last_failure is not None:
                break
            await asyncio.sleep(0.01)
        assert delivered
        assert reporter._last_failure is not None
        named = [
            message
            for message in root_log.messages
            if "reconciled.example.com" in message
        ]
        assert len(named) == 1
        assert [line for line in lines if "reconciled.example.com" in line] == []

        # The retry runs past the span the backend's accounting of the
        # identity was held on, past the hour of the line it wrote as
        # well: the notice is unchanged, so the accounting that holds it
        # to the one naming survives the span, and the retry names the
        # refusal nowhere again.
        clock[0] = 7301
        delivered.clear()
        reporter.wake_event().set()
        for _ in range(2000):
            if delivered:
                break
            await asyncio.sleep(0.01)
        assert delivered
        for _ in range(200):
            if reporter.pending_reports() == ["reconciled.example.com"]:
                break
            await asyncio.sleep(0.01)
        named = [
            message
            for message in root_log.messages
            if "reconciled.example.com" in message
        ]
        assert len(named) == 1
        assert [line for line in lines if "reconciled.example.com" in line] == []
        assert recorder.hour_suppressed_window() is None
        assert reporter._lines.hour_suppressed_window() is None
        assert reporter.pending_reports() == ["reconciled.example.com"]
    finally:
        await client.close()
        await losing_backend.close()


@pytest.mark.asyncio
async def test_a_pending_notice_retried_beyond_the_day_keeps_its_one_accounting(
    tmp_path, monkeypatch, root_log, caplog
):
    """A notice the console never stops retrying is one refusal however far
    the retries run: the accounting of the identity lives on the notice's
    own arrivals, renewed by every one of them, because a pending notice
    can be retried past the hour, past the carry span and past the whole
    day, and its own lifetime is the boundary the pair keeps. The retry
    that reaches the backend beyond the day of the first accounting
    therefore accounts the refusal nowhere again, and the one line the
    first delivery wrote stays the pair's only naming of it, whichever
    hour the retry reaches. The console whose deliveries keep failing
    reads the outcome the record kept and names the refusal nowhere
    either."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        _body, _status, _headers = deliver(form)
        # Every exchange is processed and every answer is lost, so the
        # notice stays waiting and its retries keep reaching the backend.
        delivered.append(form)
        return web.Response(status=503)

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    losing_backend = TestClient(TestServer(backend))
    await losing_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        # The hostname is refused and the first delivery reaches the
        # backend: it names the refusal in the hour's line and writes the
        # notice's outcome, and the answer is lost, so the notice stays
        # waiting and this console names the refusal nowhere.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", losing_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        clock[0] = 100
        response = await client.get("/", headers={"Host": "patient.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if delivered and reporter._last_failure is not None:
                break
            await asyncio.sleep(0.01)
        assert delivered
        assert reporter._last_failure is not None
        named = [
            message for message in root_log.messages if "patient.example.com" in message
        ]
        assert len(named) == 1
        assert [line for line in lines if "patient.example.com" in line] == []

        # A retry runs past the span a lost answer's carry keeps and past
        # the hour of the line the backend wrote, and it still accounts
        # the refusal nowhere again: the notice is unchanged, and the one
        # accounting of its identity holds past both spans.
        clock[0] = 7301
        delivered.clear()
        reporter.wake_event().set()
        for _ in range(2000):
            if delivered:
                break
            await asyncio.sleep(0.01)
        assert delivered
        for _ in range(200):
            if reporter.pending_reports() == ["patient.example.com"]:
                break
            await asyncio.sleep(0.01)
        assert reporter.pending_reports() == ["patient.example.com"]
        named = [
            message for message in root_log.messages if "patient.example.com" in message
        ]
        assert len(named) == 1

        # The next retry runs past the whole day of the first accounting as
        # well, and the notice is unchanged and still waiting: the
        # accounting of its identity is renewed by every arrival, so the
        # retry accounts the refusal nowhere again, no second line is
        # written in the later hour and no count joins a window for a line
        # the first delivery already named.
        clock[0] = 87401
        delivered.clear()
        reporter.wake_event().set()
        for _ in range(2000):
            if delivered:
                break
            await asyncio.sleep(0.01)
        assert delivered
        for _ in range(200):
            if reporter.pending_reports() == ["patient.example.com"]:
                break
            await asyncio.sleep(0.01)
        named = [
            message for message in root_log.messages if "patient.example.com" in message
        ]
        assert len(named) == 1
        assert [line for line in lines if "patient.example.com" in line] == []
        assert recorder.hour_suppressed_window() is None
        assert reporter._lines.hour_suppressed_window() is None
        assert reporter.pending_reports() == ["patient.example.com"]
    finally:
        await client.close()
        await losing_backend.close()


@pytest.mark.asyncio
async def test_a_pending_notice_recovered_past_a_day_of_failed_delivery_keeps_its_one_accounting(
    tmp_path, monkeypatch, root_log, caplog
):
    """A delivery outage can outlast every span the pair keeps: the notice
    the console holds is retried against a backend no connection reaches,
    so no arrival renews its accounting while the outage runs, and the
    whole day of the first accounting can pass with nothing delivered at
    all. The notice is unchanged through all of it, still waiting for the
    acknowledgement no answer gave, so its identity keeps the one
    accounting the first arrival took: the delivery that finally reaches
    the backend past the day accounts the refusal nowhere again, no
    second line names it in the later hour, and the console whose
    deliveries keep failing names it nowhere either, because the record
    of notices kept the outcome the first arrival wrote. The record is
    written for an unrelated notice across that day as well, and the
    update it makes must prune nothing of the outcome: the patient notice
    is still waiting, so a retry that fails past the update reads the
    outcome back and names the refusal nowhere still. The boundary the
    pair keeps is the notice's own lifetime, ended by the acknowledgement
    that resolves it or the eviction that replaces it, and no span of
    time without an arrival expires it."""
    from app import host_allowlist, host_policy

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    # A port no process listens on, for the outage below: a connection to
    # it is refused before any request byte leaves, so no arrival reaches
    # any backend while the console retries against it.
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    dead_port = probe.getsockname()[1]
    probe.close()

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        _body, _status, _headers = deliver(form)
        # Every exchange is processed and every answer is lost, so the
        # notice stays waiting and its retries keep reaching the backend.
        delivered.append(form)
        return web.Response(status=503)

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    losing_backend = TestClient(TestServer(backend))
    await losing_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        # The hostname is refused and the first delivery reaches the
        # backend: it names the refusal in the hour's line, takes the
        # notice in and writes its outcome, and the answer is lost, so the
        # notice stays waiting and this console names the refusal nowhere.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", losing_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        clock[0] = 100
        response = await client.get("/", headers={"Host": "patient.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if delivered and reporter._last_failure is not None:
                break
            await asyncio.sleep(0.01)
        assert delivered
        assert reporter._last_failure is not None
        named = [
            message for message in root_log.messages if "patient.example.com" in message
        ]
        assert len(named) == 1

        # The backend becomes unreachable, and the notice is retried
        # against the dead port for a span that outlasts the whole day of
        # the first accounting: no connection opens, so no arrival reaches
        # any backend and nothing renews the accounting anywhere. The
        # console reads the outcome the first arrival wrote and names the
        # refusal nowhere while the retries fail.
        delivered.clear()
        monkeypatch.setattr(supervisor, "BACKEND_PORT", dead_port)
        await asyncio.sleep(0.3)
        assert delivered == []
        assert reporter.pending_reports() == ["patient.example.com"]
        assert [line for line in lines if "patient.example.com" in line] == []
        assert recorder.hour_suppressed_window() is None
        assert reporter._lines.hour_suppressed_window() is None

        # The whole day of the first accounting has passed with no arrival
        # at all, and the record the pair shares is written for an
        # unrelated notice beside the patient one: the outcome the first
        # arrival wrote must survive the update's prune, because the
        # notice it names is still waiting for the acknowledgement no
        # answer gave, and a retry of it that fails again reads the outcome
        # back and names the refusal nowhere. The patient notice's facts
        # are stamped at the row's first accounting and the unrelated
        # one's at the day's far side, so the span between them is the
        # whole day.
        patient_id = reporter._pending_ids["patient.example.com"]
        host_policy.record_notice_receipt(patient_id, 100)
        host_policy.record_notice_accounted(patient_id, 100)
        host_policy.record_notice_receipt("an-unrelated-notice", 86599)
        host_policy.record_notice_accounted("an-unrelated-notice", 86599)
        assert host_policy.notice_accounted_has(patient_id)
        reporter.wake_event().set()
        await asyncio.sleep(0.3)
        assert delivered == []
        assert [line for line in lines if "patient.example.com" in line] == []
        assert recorder.hour_suppressed_window() is None
        assert reporter._lines.hour_suppressed_window() is None

        # The backend answers again past the whole day, and the retry that
        # finally reaches it accounts the refusal nowhere again: the
        # identity's accounting was never ended, by an acknowledgement or
        # by an eviction, and the day that passed with no arrival expires
        # nothing. One line names the refusal, the one the first delivery
        # wrote, and no count joins any window for it.
        clock[0] = 86601
        monkeypatch.setattr(supervisor, "BACKEND_PORT", losing_backend.server.port)
        delivered.clear()
        reporter.wake_event().set()
        for _ in range(2000):
            if delivered:
                break
            await asyncio.sleep(0.01)
        assert delivered
        named = [
            message for message in root_log.messages if "patient.example.com" in message
        ]
        assert len(named) == 1
        assert [line for line in lines if "patient.example.com" in line] == []
        assert recorder.hour_suppressed_window() is None
        assert reporter._lines.hour_suppressed_window() is None
        assert reporter.pending_reports() == ["patient.example.com"]
    finally:
        await client.close()
        await losing_backend.close()


@pytest.mark.asyncio
async def test_a_pending_notices_one_accounting_survives_fifty_intervening_acknowledged_notices(
    tmp_path, monkeypatch, root_log, caplog
):
    """The notices of fifty other hostnames are delivered and acknowledged
    between one waiting notice's arrivals, and every one of them resolves
    as its answer lands: the accounted-notice marks stay bounded through
    them all without evicting the one whose notice is still waiting,
    because the bound is reconciled with the record of notices the pair
    shares, which the console trims as each answer resolves the notice it
    answered, so the resolved identities leave the bound first and the
    waiting notice's accounting survives however many acknowledged
    notices arrive around it. The hour of the acknowledged reports rolls
    over before the waiting notice's next retry can leave, and the retry
    that lands past it accounts the refusal nowhere again: no second line
    names the refusal, and the window the held-back lines opened pays its
    one summary untouched by the retry."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        _body, _status, headers = deliver(form)
        if form.get("host") == "waiting.example.com":
            # The backend takes this notice in and accounts it, and every
            # answer to it is lost, so the notice stays waiting and its
            # retries keep reaching the backend.
            return web.Response(status=503)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if reporter.pending_reports() == ["waiting.example.com"]:
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the brief notices never resolved")

        # The hostname is refused and its report reaches the backend: it
        # names the refusal in the hour's line and writes the notice's
        # outcome, and the answer is lost, so the notice stays waiting.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        clock[0] = 100
        response = await client.get("/", headers={"Host": "waiting.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if delivered and reporter._last_failure is not None:
                break
            await asyncio.sleep(0.01)
        assert reporter._last_failure is not None
        named = [
            message for message in root_log.messages if "waiting.example.com" in message
        ]
        assert len(named) == 1
        assert reporter.pending_reports() == ["waiting.example.com"]

        # Fifty other hostnames are refused, each reported, delivered and
        # acknowledged before the next: their notices resolve as their
        # answers land, the console trims their entries from the record of
        # notices, and the backend's accounted-notice bound is reconciled
        # with what that record keeps through all of them. The waiting
        # notice is staged to the queue's newest place before each brief,
        # the way its repeat refusals would move it, so every brief's
        # report is delivered and resolved before the next waiting retry
        # takes the worker's turn back.
        for index in range(50):
            clock[0] = 200 + index
            response = await client.get(
                "/", headers={"Host": f"brief{index}.example.com"}
            )
            assert response.status == 421
            reporter._pending.move_to_end("waiting.example.com")
            await settle()
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 31
        assert reporter.pending_reports() == ["waiting.example.com"]

        # The hour of the fifty acknowledged reports rolls over before the
        # waiting notice's next retry can leave, and the retry that lands
        # past it accounts the refusal nowhere again: its accounting
        # survived the fifty intervening notices, so no second line names
        # it, and the window the fifty held-back lines opened pays its one
        # summary untouched by the retry.
        clock[0] = 3900
        delivered.clear()
        reporter.wake_event().set()
        for _ in range(2000):
            if any(form.get("host") == "waiting.example.com" for form in delivered):
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert any(form.get("host") == "waiting.example.com" for form in delivered)
        for _ in range(200):
            if reporter.pending_reports() == ["waiting.example.com"]:
                break
            await asyncio.sleep(0.01)
        named = [
            message for message in root_log.messages if "waiting.example.com" in message
        ]
        assert len(named) == 1
        assert [line for line in lines if "waiting.example.com" in line] == []
        assert reporter.pending_reports() == ["waiting.example.com"]
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(backend_summaries) == 1
        assert "suppressed 31 host-refusal log lines" in backend_summaries[0]
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_failed_notice_retried_past_the_hours_pace_names_its_refusal_nowhere_again(
    tmp_path, monkeypatch, root_log, caplog
):
    """A notice whose every delivery fails is named once by this console,
    in the line its first failure spent, and the hour that rolls the
    hostname's pace away grants its later retries nothing: the line was
    spent for the notice itself, and the notice is unchanged, so its own
    lifetime holds its retries to the one naming wherever the hour has
    rolled to, until the acknowledgement resolves it or the pending queue
    evicts it. The one line stays the pair's only naming of the refusal,
    and no summary counts a line the console spent."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    attempts = []

    async def unreachable(session, port, token, host, reporter):
        attempts.append(host)
        raise OSError("no connection ever opened for this report")

    monkeypatch.setattr(supervisor, "_send_refusal_notice", unreachable)
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])
        monkeypatch.setattr(supervisor, "BACKEND_PORT", 6767)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")

        # The hostname is refused while no backend can be told, and the
        # first failed delivery names the refusal in this console's line,
        # spent for the notice the failed delivery carried.
        clock[0] = 10
        response = await client.get("/", headers={"Host": "paced.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if attempts and any("paced.example.com" in line for line in lines):
                break
            await asyncio.sleep(0.01)
        assert attempts == ["paced.example.com"]
        named_here = [line for line in lines if "paced.example.com" in line]
        assert len(named_here) == 1

        # The retry runs past the hour of that line: the pace has rolled,
        # and the unchanged notice still holds its refusal to the one
        # naming its first failure spent, so the retry writes no second
        # line in the later hour.
        clock[0] = 3701
        reporter.wake_event().set()
        for _ in range(2000):
            if len(attempts) >= 2:
                break
            await asyncio.sleep(0.01)
        assert attempts == ["paced.example.com", "paced.example.com"]
        await asyncio.sleep(0.05)
        assert [line for line in lines if "paced.example.com" in line] == named_here
        assert [
            message for message in root_log.messages if "paced.example.com" in message
        ] == []
        assert reporter._lines.hour_suppressed_window() is None
        assert reporter.pending_reports() == ["paced.example.com"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_a_backend_dying_between_its_receipt_and_its_record_leaves_the_refusal_to_the_console(
    tmp_path, monkeypatch, root_log, caplog
):
    """The receipt a backend writes for a notice proves the notice reached
    a backend that took it in, and nothing more: the refusal it carried is
    named only once the notice's accounting completes, and a backend that
    dies between the two leaves the refusal named nowhere. The console
    whose delivery failed reads the outcome, never the receipt alone, so
    it accounts the refusal itself, in the one line the pair owes it, and
    the eviction that later clears the notice counts nothing for a
    refusal this console already named."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(supervisor.host_policy, "REFUSED_HOSTS_LIMIT", 3)
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    receipted = [False]
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        if form.get("host") == "crashed.example.com" and not receipted[0]:
            # The backend takes this one notice in, writes the receipt the
            # two processes share, and dies before it records the refusal
            # the notice carried: the accounting never completes, and every
            # later exchange fails the same way, processed by nothing.
            receipted[0] = True
            host_allowlist.record_notice_receipt(form.get("notice", ""), time.time())
            return web.Response(status=503)
        return web.Response(status=503)

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    failing_backend = TestClient(TestServer(backend))
    await failing_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        # The backend takes the notice in and dies before the record: the
        # console's failure path reads the outcome the accounting would have
        # retained, finds none, and names the refusal itself, in the one
        # line the pair owes it.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", failing_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        clock[0] = 10
        response = await client.get("/", headers={"Host": "crashed.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if receipted[0] and reporter._last_failure is not None:
                break
            await asyncio.sleep(0.01)
        assert receipted[0]
        assert reporter._last_failure is not None
        named_here = [line for line in lines if "crashed.example.com" in line]
        assert len(named_here) == 1
        assert [
            message for message in root_log.messages if "crashed.example.com" in message
        ] == []

        # Three newer refusals overflow the pending queue and evict the
        # notice whose accounting the console took over: the eviction counts
        # nothing for it, because the refusal is named already, and no
        # window opens for any of the names this console named in lines.
        for index in range(3):
            clock[0] = 20 + 10 * index
            response = await client.get(
                "/", headers={"Host": f"later{index}.example.com"}
            )
            assert response.status == 421
        assert reporter.pending_reports() == [
            "later0.example.com",
            "later1.example.com",
            "later2.example.com",
        ]
        assert reporter._lines.hour_suppressed_window() is None
        assert [line for line in lines if "crashed.example.com" in line] == named_here
    finally:
        await client.close()
        await failing_backend.close()


@pytest.mark.asyncio
async def test_a_backend_dying_after_its_outcome_leaves_the_refusal_unnamed_not_named_twice(
    tmp_path, monkeypatch, root_log, caplog
):
    """The backend assigns the naming of a refusal before it delivers the
    line: the outcome is written to the record the two processes share
    first, and the warning that names the host follows it. A backend that
    dies between the two leaves the refusal unnamed, because the outcome
    it already wrote is the pair's word that this backend owns the
    naming, and the console whose delivery failed reads that word and
    names the refusal nowhere itself: the pair prefers one refusal named
    nowhere to one named twice, and the line that escaped a dying
    backend's ownership is the double the order exists to bar."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(supervisor.host_policy, "REFUSED_HOSTS_LIMIT", 3)
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    dying = [False]
    backend_app = Flask(__name__)

    real_accounted = host_allowlist.record_notice_accounted

    def dying_accounted(notice_id, accounted_at, path=None):
        """The outcome reaches the record, and the process dies right
        after it: whatever the backend had left to do never runs."""
        real_accounted(notice_id, accounted_at, path)
        dying[0] = True
        raise RuntimeError("the backend died after its record")

    monkeypatch.setattr(host_allowlist, "record_notice_accounted", dying_accounted)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        try:
            _body, _status, _headers = deliver(form)
        except RuntimeError:
            return web.Response(status=503)
        return web.Response(status=503)

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    dying_backend = TestClient(TestServer(backend))
    await dying_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        # The hostname is refused and the delivery reaches the backend:
        # it takes the notice in, writes the outcome that assigns the
        # naming to it, and dies before the line that naming owed. The
        # console's failure path reads the outcome and names the refusal
        # nowhere, and no line of either layer names it.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", dying_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        clock[0] = 10
        response = await client.get("/", headers={"Host": "claimed.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if dying[0] and reporter._last_failure is not None:
                break
            await asyncio.sleep(0.01)
        assert dying[0]
        assert reporter._last_failure is not None
        assert [
            message for message in root_log.messages if "claimed.example.com" in message
        ] == []
        assert [line for line in lines if "claimed.example.com" in line] == []
        assert reporter.pending_reports() == ["claimed.example.com"]

        # Three newer refusals overflow the pending queue and evict the
        # notice whose outcome says the backend owns its naming: the
        # eviction counts nothing for it, however the crash left the
        # naming, and no window opens.
        for index in range(3):
            clock[0] = 20 + 10 * index
            response = await client.get(
                "/", headers={"Host": f"later{index}.example.com"}
            )
            assert response.status == 421
        assert reporter.pending_reports() == [
            "later0.example.com",
            "later1.example.com",
            "later2.example.com",
        ]
        assert reporter._lines.hour_suppressed_window() is None
    finally:
        await client.close()
        await dying_backend.close()


@pytest.mark.asyncio
async def test_a_replacement_notice_carries_the_hostnames_pace_and_counts_its_held_back_refusal(
    tmp_path, monkeypatch, root_log, caplog
):
    """The per-host pace a spent line bought belongs to the hostname and
    not to the notice whose failure spent it: a fresh notice of the same
    hostname carries that pace in its report, so the backend holds the
    fresh refusal's line back and writes no second line for the
    hostname within the hour, and the fresh refusal, named by no line,
    counts as suppressed on whichever side holds its line back. Every
    refusal of the five ends named exactly once: the old one and the
    neighbour in this console's lines, the two remaining neighbours in the
    backend's, and the fresh one in the summary the backend's window
    owes."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(supervisor.host_policy, "REFUSED_HOSTS_LIMIT", 3)
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    refusing = [True]
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        if refusing[0]:
            # The backend refuses every exchange without processing it, so
            # no notice is taken in and no refusal is named there.
            return web.Response(status=503)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        # The hostname is refused and its report taken nowhere: the failure
        # names the refusal in this console's line, spent for the notice the
        # failed delivery carried.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        clock[0] = 10
        response = await client.get("/", headers={"Host": "replaced.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if reporter._last_failure is not None:
                break
            await asyncio.sleep(0.01)
        assert reporter._last_failure is not None
        named_here = [line for line in lines if "replaced.example.com" in line]
        assert len(named_here) == 1

        # The worker is held back by one long pace, so the pending queue
        # fills by its own mechanics: two newer refusals fill it and a
        # third evicts the old notice of the refused hostname, whose
        # failure already counted its line, so the eviction counts
        # nothing for it.
        monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 10000)
        clock[0] = 20
        response = await client.get("/", headers={"Host": "later0.example.com"})
        assert response.status == 421
        clock[0] = 30
        response = await client.get("/", headers={"Host": "later1.example.com"})
        assert response.status == 421
        clock[0] = 40
        response = await client.get("/", headers={"Host": "later2.example.com"})
        assert response.status == 421
        assert reporter.pending_reports() == [
            "later0.example.com",
            "later1.example.com",
            "later2.example.com",
        ]

        # The worker is let loose for one take: the neighbour whose notice
        # is now the oldest is refused by the backend as well, and its
        # failure names its refusal in this console's line, spent for its
        # own notice. The frozen clock holds every later take back, so the
        # queue behind it changes nothing while the line lands.
        monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
        reporter.wake_event().set()
        for _ in range(2000):
            if any("later0.example.com" in line for line in lines):
                break
            await asyncio.sleep(0.01)
        assert any("later0.example.com" in line for line in lines)
        assert [line for line in lines if "replaced.example.com" in line] == named_here

        # The hostname is refused again while the worker is held back: the
        # fresh notice that queues in its place evicts the neighbour whose
        # failure counted its line, so the eviction counts nothing, and the
        # hour's line budget for the hostname is spent already, so no layer
        # will write the fresh refusal a line: this console counts it into
        # its own window at the queueing, exactly once, the way a held-back
        # line is counted.
        monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 10000)
        clock[0] = 50
        response = await client.get("/", headers={"Host": "replaced.example.com"})
        assert response.status == 421
        assert reporter.pending_reports() == [
            "later1.example.com",
            "later2.example.com",
            "replaced.example.com",
        ]
        own = reporter._lines.hour_suppressed_window()
        assert own is not None
        assert own[0] == 1
        assert own[1] == 50

        # The backend recovers and the reports drain: the fresh notice's
        # report carries the hostname's pace, the time of the line the old
        # failure spent, so the backend holds the fresh refusal's line back
        # and writes none of its own for the hostname within the hour. The
        # fresh refusal is named by no line, so the console counts it into
        # its own window at the queueing, exactly once, and the report
        # carries that count along, so the backend's window owes the pair
        # the one summary it counts. The two neighbours' first reports name
        # their refusals in lines of their own.
        monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
        refusing[0] = False
        delivered.clear()
        reporter.wake_event().set()
        for _ in range(6000):
            if not reporter.pending_reports():
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert reporter.pending_reports() == []
        replaced_forms = [
            form for form in delivered if form.get("host") == "replaced.example.com"
        ]
        assert replaced_forms
        assert all(form.get("logged") is not None for form in replaced_forms)
        assert float(replaced_forms[0]["logged"]) == 10.0
        backend_named = [
            message for message in root_log.messages if "refused a request" in message
        ]
        assert (
            len(
                [
                    message
                    for message in backend_named
                    if "replaced.example.com" in message
                ]
            )
            == 0
        )
        assert (
            len(
                [
                    message
                    for message in backend_named
                    if "later1.example.com" in message
                ]
            )
            == 1
        )
        assert (
            len(
                [
                    message
                    for message in backend_named
                    if "later2.example.com" in message
                ]
            )
            == 1
        )
        assert [line for line in lines if "replaced.example.com" in line] == named_here
        assert not any(
            "later1.example.com" in line or "later2.example.com" in line
            for line in lines
        )
        window = recorder.hour_suppressed_window()
        assert window is not None
        assert window[0] == 1
        assert window[1] >= 50
        assert reporter._lines.hour_suppressed_window() is None
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_prolonged_outage_after_a_dropped_exchange_keeps_the_one_summary_with_the_backend(
    tmp_path, monkeypatch, root_log, caplog
):
    """An already-due window travels with a report the backend processes
    and summarizes before the connection drops without any response byte.
    The delivery counts as possibly delivered, because the exchange had
    its connection open, and the backend then stays unreachable past the
    window's hour with no acknowledgement: the console never emits the
    copy it kept, so a refusal arriving in the prolonged outage writes no
    summary here. The pair leaves the window to the acknowledgement
    protocol instead: the retry that reaches the recovered backend
    carries the copy, the backend folds a window it still counts nowhere,
    and the acknowledgement names the window among the IDs it has
    completed, so the console discards its copy: the pair has logged the
    one summary the window owes, from the backend alone."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    answer = {"dropped": True}
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        if answer["dropped"]:
            # The backend takes a moment of the shared clock to process the
            # report, after this console's carry began, and logs the
            # summary the carried window owed.
            clock[0] += 1
        notice_route = deliver(form)
        if notice_route[1] != 204:
            return web.Response(status=503)
        if answer["dropped"]:
            # The backend has taken the report in and logged the summary the
            # carried window owed, and then the connection drops before any
            # response byte leaves: the acknowledgement this route built
            # never reaches the wire, so no answer arrives at all.
            answer["dropped"] = False
            request.transport.close()
            return web.Response(
                status=204,
                headers={
                    supervisor.TOKEN_HEADER: "the-supervisor-token",
                    **notice_route[2],
                },
            )
        delivered.append(form)
        _body, _status, headers = notice_route
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    dropping_backend = TestClient(TestServer(backend))
    await dropping_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    recovered_backend = None
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        # The outage spends the hour's cap of lines and holds the rest back,
        # which opens the console's suppressed window.
        for index in range(25):
            clock[0] = index
            response = await client.get(
                "/", headers={"Host": f"down{index}.example.com"}
            )
            assert response.status == 421
        named = [line for line in lines if line.startswith("Refused")]
        assert len(named) == supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR

        # The window is already due when the first report carries it, and the
        # backend that takes the report in logs its summary before dropping
        # the connection without any response byte. The console stamps the
        # failure of the exchange itself, so the wait ends only after the
        # exchange has failed here, whatever the notice's receipt then holds
        # the failure from naming the hostname again.
        clock[0] = 3700
        monkeypatch.setattr(supervisor, "BACKEND_PORT", dropping_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for _ in range(2000):
            if not answer["dropped"] and reporter._last_failure is not None:
                break
            await asyncio.sleep(0.01)
        assert not answer["dropped"]
        assert reporter._last_failure is not None

        # The backend becomes unreachable, and the outage outlasts the
        # window's hour with no acknowledgement of any kind in between.
        await dropping_backend.close()
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        clock[0] = 3700 + int(supervisor.host_policy.HOUR_SECONDS)

        # A refusal arrives in the prolonged outage: the console emits no
        # second summary for a window the report's exchange carried on an
        # open connection, whatever became of the answer, so the copy waits
        # in flight for the backend to answer again.
        response = await client.get("/", headers={"Host": "late.example.com"})
        assert response.status == 421
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert console_summaries == []

        # The backend recovers, and the retry reaches it: the report carries
        # the window again, the backend folds a window it still counts
        # nowhere, and the acknowledgement names its ID among the windows
        # the backend has completed, so the console discards its copy.
        recovered_backend = TestClient(TestServer(backend))
        await recovered_backend.start_server()
        monkeypatch.setattr(supervisor, "BACKEND_PORT", recovered_backend.server.port)
        for _ in range(2000):
            if delivered:
                break
            await asyncio.sleep(0.01)
        assert delivered
        for _ in range(6000):
            if not reporter.pending_reports():
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert reporter.pending_reports() == []

        # A later report carries no copy of the window: the console discarded
        # its copy when the acknowledgement named it completed.
        delivered.clear()
        clock[0] += 1
        response = await client.get("/", headers={"Host": "witness.example.com"})
        assert response.status == 421
        for _ in range(6000):
            if delivered:
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert "suppressed" not in delivered[0]
        assert "suppressed_id" not in delivered[0]

        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert console_summaries == []
        assert len(backend_summaries) == 1
        assert "suppressed 5 host-refusal log lines" in backend_summaries[0]
    finally:
        await client.close()
        if recovered_backend is not None:
            await recovered_backend.close()


@pytest.mark.asyncio
async def test_a_connect_phase_stall_leaves_the_carried_window_unsent(
    tmp_path, monkeypatch, root_log, caplog
):
    """An already-due window travels with a report whose connection stalls
    before it ever opens: the session's one pool slot is held by another
    long-lived request, so the report waits for the slot inside its
    connect phase and no request byte of it ever leaves for any backend.
    The stall resolves as the connect timeout, the connector's own
    failure to open a connection, so the window stays unsent and the
    sustained-outage emission stays available: once the backend has been
    unreachable past the window's hour with no acknowledgement of any
    kind, a refusal arriving in that outage emits the window here, once,
    because nothing could have summarized it anywhere."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        _body, _status, headers = deliver(form)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    # A request this route holds open occupies the session's one pool slot:
    # the pool wait runs inside a report's connect phase, so a report sent
    # on the same session waits there for the slot, where the connect
    # timeout is what ends the wait, and no request byte of it leaves.
    slot_entered = asyncio.Event()
    slot_release = asyncio.Event()

    async def hold(request):
        slot_entered.set()
        await slot_release.wait()
        return web.Response(text="held")

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    backend.router.add_route("GET", "/hold", hold)
    stall_backend = TestClient(TestServer(backend))
    await stall_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    hold_task = None
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        # The delivery worker's session is built over a connector of one
        # slot, with the timeout the worker itself asks for, so a long-lived
        # request on it can hold a report's connect phase closed.
        real_client_session = supervisor.ClientSession
        made = []

        def one_slot_session(*args, **kwargs):
            kwargs["connector"] = TCPConnector(limit=1)
            session = real_client_session(*args, **kwargs)
            made.append(session)
            return session

        monkeypatch.setattr(supervisor, "ClientSession", one_slot_session)

        # The unresolved copy's return from a delivery is how this test
        # sees the stalled exchange end.
        restored = []
        real_restore = reporter.restore_carried_summary

        def recording_restore(carried, reached=False):
            restored.append(reached)
            real_restore(carried, reached)

        monkeypatch.setattr(reporter, "restore_carried_summary", recording_restore)

        # A port nothing listens on, so the first report of the outage is
        # refused at the connect.
        with socket.socket() as reserve:
            reserve.bind(("127.0.0.1", 0))
            refused_port = reserve.getsockname()[1]

        # The outage spends the hour's cap of lines and holds the rest back,
        # which opens the console's suppressed window.
        for index in range(25):
            clock[0] = index
            response = await client.get(
                "/", headers={"Host": f"down{index}.example.com"}
            )
            assert response.status == 421
        named = [line for line in lines if line.startswith("Refused")]
        assert len(named) == supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR

        # The first report reaches for a port nothing answers and is
        # refused at the connect, so no request byte of it ever leaves: the
        # window stays unsent in the slot, and the attempt builds the
        # session the stall needs.
        clock[0] = 3700
        monkeypatch.setattr(supervisor, "BACKEND_PORT", refused_port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for _ in range(2000):
            if made and reporter._last_failure is not None:
                break
            await asyncio.sleep(0.01)
        assert made
        assert reporter._last_failure is not None
        # The outage already named the refusal the report carries in the
        # console's own hour of lines, so the failure the connect refusal
        # reports counts nothing and writes no line beside the one the
        # refusal already has.
        named = [line for line in lines if line.startswith("Refused")]
        assert len(named) == supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR
        restored.clear()

        # The held request takes the one pool slot, and the report the
        # console then retries carries the window again on the same session,
        # against a backend that would answer it: the connect phase waits
        # for the slot, and the timeout that ends the wait is the connect
        # one, before any connection for the report ever opened.
        async def hold_the_slot():
            async with made[0].get(
                f"http://127.0.0.1:{stall_backend.server.port}/hold",
                timeout=ClientTimeout(total=None),
            ) as response:
                await response.read()

        hold_task = asyncio.create_task(hold_the_slot())
        await slot_entered.wait()
        monkeypatch.setattr(supervisor, "BACKEND_PORT", stall_backend.server.port)
        clock[0] += 0.06
        for _ in range(1500):
            if restored:
                break
            await asyncio.sleep(0.01)
        assert restored
        slot_release.set()
        await hold_task
        hold_task = None

        # The backend becomes unreachable, and the outage outlasts the
        # window's hour with no acknowledgement of any kind in between.
        await stall_backend.close()
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        clock[0] = 3700 + int(supervisor.host_policy.HOUR_SECONDS)

        # A refusal arrives in the prolonged outage: the stalled exchange
        # never opened a connection, so no request byte of the window ever
        # left for any backend, and the console emits it here, once, the
        # sustained-outage case.
        response = await client.get("/", headers={"Host": "late.example.com"})
        assert response.status == 421
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert len(console_summaries) == 1
        assert console_summaries[0].startswith(
            "Suppressed 5 host-refusal lines between"
        )

        # The emission is the window's one summary: a later refusal in the
        # same outage writes no second line here.
        response = await client.get("/", headers={"Host": "again.example.com"})
        assert response.status == 421
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert len(console_summaries) == 1

        # No report ever reached the backend, so it holds and logs nothing
        # of the window.
        assert delivered == []
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert backend_summaries == []
    finally:
        if hold_task is not None:
            hold_task.cancel()
            try:
                await hold_task
            except asyncio.CancelledError:
                pass
        await client.close()


@pytest.mark.asyncio
async def test_a_retry_reaching_the_backend_more_than_an_hour_later_folds_the_window_nowhere(
    tmp_path, monkeypatch, root_log, caplog
):
    """An already-due window travels with a report the backend processes
    and summarizes before the connection drops without any response byte,
    and the backend then stays unreachable more than an hour past the
    moment it processed that report, while the console's copy is still
    within the span it may keep re-carrying a sent window no answer
    resolved. The retry that reaches the recovered backend meets one that
    still remembers the window's ID, so the re-carried copy folds nowhere
    and the backend logs no second summary: the pair keeps the one summary
    the window owes, the backend's, and the console discards its copy when
    the acknowledgement names the window completed."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    answer = {"dropped": True}
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        if answer["dropped"]:
            # The backend takes a moment of the shared clock to process the
            # report, after this console's carry began, and logs the
            # summary the carried window owed.
            clock[0] += 1
        notice_route = deliver(form)
        if notice_route[1] != 204:
            return web.Response(status=503)
        if answer["dropped"]:
            # The backend has taken the report in and logged the summary the
            # carried window owed, and then the connection drops before any
            # response byte leaves: the acknowledgement this route built
            # never reaches the wire, so no answer arrives at all.
            answer["dropped"] = False
            request.transport.close()
            return web.Response(
                status=204,
                headers={
                    supervisor.TOKEN_HEADER: "the-supervisor-token",
                    **notice_route[2],
                },
            )
        delivered.append(form)
        _body, _status, headers = notice_route
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    dropping_backend = TestClient(TestServer(backend))
    await dropping_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    recovered_backend = None
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        # The outage spends the hour's cap of lines and holds the rest back,
        # which opens the console's suppressed window.
        for index in range(25):
            clock[0] = index
            response = await client.get(
                "/", headers={"Host": f"down{index}.example.com"}
            )
            assert response.status == 421
        named = [line for line in lines if line.startswith("Refused")]
        assert len(named) == supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR

        # The window is already due when the first report carries it, and the
        # backend that takes the report in logs its summary before dropping
        # the connection without any response byte. The console stamps the
        # failure of the exchange itself, so the wait ends only after the
        # exchange has failed here, whatever the notice's receipt then holds
        # the failure from naming the hostname again.
        clock[0] = 3700
        monkeypatch.setattr(supervisor, "BACKEND_PORT", dropping_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for _ in range(2000):
            if not answer["dropped"] and reporter._last_failure is not None:
                break
            await asyncio.sleep(0.01)
        assert not answer["dropped"]
        assert reporter._last_failure is not None

        # The backend becomes unreachable, and the outage outlasts the
        # window's hour, running more than an hour past the moment the
        # backend processed the report, with no acknowledgement of any kind
        # in between, while the carry is still within the span the console
        # may keep re-carrying its unresolved sent copy.
        await dropping_backend.close()
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        clock[0] = 3700 + int(supervisor.host_policy.HOUR_SECONDS) + 60

        # A refusal arrives in the prolonged outage: the console emits no
        # second summary for a window the report's exchange carried on an
        # open connection, so the copy waits in flight for the backend to
        # answer again.
        response = await client.get("/", headers={"Host": "late.example.com"})
        assert response.status == 421
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert console_summaries == []

        # The backend recovers, and the retry reaches it more than an hour
        # after it processed the report: the backend still remembers the
        # window's ID, so the re-carried copy folds nowhere and no second
        # summary is logged, and the acknowledgement names the window among
        # the IDs the backend has completed, so the console discards its
        # copy.
        recovered_backend = TestClient(TestServer(backend))
        await recovered_backend.start_server()
        monkeypatch.setattr(supervisor, "BACKEND_PORT", recovered_backend.server.port)
        for _ in range(2000):
            if delivered:
                break
            await asyncio.sleep(0.01)
        assert delivered
        for _ in range(6000):
            if not reporter.pending_reports():
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert reporter.pending_reports() == []

        # A later report carries no copy of the window: the console discarded
        # its copy when the acknowledgement named it completed.
        delivered.clear()
        clock[0] += 1
        response = await client.get("/", headers={"Host": "witness.example.com"})
        assert response.status == 421
        for _ in range(6000):
            if delivered:
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert "suppressed" not in delivered[0]
        assert "suppressed_id" not in delivered[0]

        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert console_summaries == []
        assert len(backend_summaries) == 1
        assert "suppressed 5 host-refusal log lines" in backend_summaries[0]
    finally:
        await client.close()
        if recovered_backend is not None:
            await recovered_backend.close()


@pytest.mark.asyncio
async def test_a_carry_past_the_retention_horizon_drops_the_unresolved_sent_copy(
    tmp_path, monkeypatch, root_log, caplog
):
    """An already-due window travels with a report the backend processes
    and summarizes before the connection drops without any response byte,
    and the backend then stays unreachable past the whole span the console
    may keep re-carrying its unresolved sent copy. The console drops the
    copy outright rather than re-carry a window whose ID no backend
    remembers anymore: nothing about the window reaches the recovered
    backend, no report carries a copy of it, and no second summary is
    logged anywhere, so the pair is left with the one summary the backend
    already logged, losing the copy's claim rather than logging the window
    twice."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    answer = {"dropped": True}
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        if answer["dropped"]:
            # The backend takes a moment of the shared clock to process the
            # report, after this console's carry began, and logs the
            # summary the carried window owed.
            clock[0] += 1
        notice_route = deliver(form)
        if notice_route[1] != 204:
            return web.Response(status=503)
        if answer["dropped"]:
            # The backend has taken the report in and logged the summary the
            # carried window owed, and then the connection drops before any
            # response byte leaves: the acknowledgement this route built
            # never reaches the wire, so no answer arrives at all.
            answer["dropped"] = False
            request.transport.close()
            return web.Response(
                status=204,
                headers={
                    supervisor.TOKEN_HEADER: "the-supervisor-token",
                    **notice_route[2],
                },
            )
        delivered.append(form)
        _body, _status, headers = notice_route
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    dropping_backend = TestClient(TestServer(backend))
    await dropping_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    recovered_backend = None
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        # The outage spends the hour's cap of lines and holds the rest back,
        # which opens the console's suppressed window.
        for index in range(25):
            clock[0] = index
            response = await client.get(
                "/", headers={"Host": f"down{index}.example.com"}
            )
            assert response.status == 421
        named = [line for line in lines if line.startswith("Refused")]
        assert len(named) == supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR

        # The window is already due when the first report carries it, and the
        # backend that takes the report in logs its summary before dropping
        # the connection without any response byte. The console stamps the
        # failure of the exchange itself, so the wait ends only after the
        # exchange has failed here, whatever the notice's receipt then holds
        # the failure from naming the hostname again.
        clock[0] = 3700
        monkeypatch.setattr(supervisor, "BACKEND_PORT", dropping_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for _ in range(2000):
            if not answer["dropped"] and reporter._last_failure is not None:
                break
            await asyncio.sleep(0.01)
        assert not answer["dropped"]
        assert reporter._last_failure is not None

        # The backend becomes unreachable, and the outage outlasts the
        # whole span the console may keep re-carrying its unresolved sent
        # copy, twice the window's hour, with no acknowledgement of any
        # kind in between.
        await dropping_backend.close()
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        clock[0] = 3700 + 2 * int(supervisor.host_policy.HOUR_SECONDS) + 60

        # A refusal arrives past that span: the console drops its unresolved
        # sent copy outright, emitting nothing here, because re-carrying it
        # again would meet a backend that no longer remembers the window's
        # ID and would log a second summary, so the pair loses the one
        # summary the backend may never have taken rather than risk the
        # second line.
        response = await client.get("/", headers={"Host": "late.example.com"})
        assert response.status == 421
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert console_summaries == []

        # The backend recovers, and the reports that reach it carry no copy
        # of the window: the console dropped the one it held, and its own
        # recorder's window was carried out long ago, so no form names the
        # window and the backend folds nothing in and logs nothing.
        recovered_backend = TestClient(TestServer(backend))
        await recovered_backend.start_server()
        monkeypatch.setattr(supervisor, "BACKEND_PORT", recovered_backend.server.port)
        for _ in range(2000):
            if delivered:
                break
            await asyncio.sleep(0.01)
        assert delivered
        for _ in range(6000):
            if not reporter.pending_reports():
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert reporter.pending_reports() == []
        for form in delivered:
            assert "suppressed" not in form
            assert "suppressed_id" not in form

        # A later witness report carries no copy of the window either: the
        # slot is empty, so the console has nothing left to re-carry.
        delivered.clear()
        clock[0] += 1
        response = await client.get("/", headers={"Host": "witness.example.com"})
        assert response.status == 421
        for _ in range(6000):
            if delivered:
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert "suppressed" not in delivered[0]
        assert "suppressed_id" not in delivered[0]

        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert console_summaries == []
        assert len(backend_summaries) == 1
        assert "suppressed 5 host-refusal log lines" in backend_summaries[0]
    finally:
        await client.close()
        if recovered_backend is not None:
            await recovered_backend.close()


@pytest.mark.asyncio
async def test_a_recovery_past_the_retention_horizon_with_no_refusal_drops_the_stale_carry(
    tmp_path, monkeypatch, root_log, caplog
):
    """An already-due window travels with a report the backend processes
    and summarizes before the connection drops without any response byte,
    and the backend then stays unreachable past the whole span the console
    may keep re-carrying its unresolved sent copy, with no refusal
    arriving at the console in between: the local emission never runs, so
    the slot is the only place the stale copy lives, and the worker's own
    retry of the report the drop left pending is what reaches the
    recovered backend. The slot ages out on the same span the backend
    remembers the window's ID, so no report carries the copy to a backend
    that has pruned the ID and would fold it into a fresh window and count
    its lines a second time: the pair keeps the one summary the backend
    already logged, and the take falls through to the recorder's own
    window, which the outage long ago carried out, so it carries nothing."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    answer = {"dropped": True}
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        if answer["dropped"]:
            # The backend takes a moment of the shared clock to process the
            # report, after this console's carry began, and logs the
            # summary the carried window owed.
            clock[0] += 1
        notice_route = deliver(form)
        if notice_route[1] != 204:
            return web.Response(status=503)
        if answer["dropped"]:
            # The backend has taken the report in and logged the summary the
            # carried window owed, and then the connection drops before any
            # response byte leaves: the acknowledgement this route built
            # never reaches the wire, so no answer arrives at all.
            answer["dropped"] = False
            request.transport.close()
            return web.Response(
                status=204,
                headers={
                    supervisor.TOKEN_HEADER: "the-supervisor-token",
                    **notice_route[2],
                },
            )
        delivered.append(form)
        _body, _status, headers = notice_route
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    dropping_backend = TestClient(TestServer(backend))
    await dropping_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    recovered_backend = None
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        # The outage spends the hour's cap of lines and holds the rest back,
        # which opens the console's suppressed window.
        for index in range(25):
            clock[0] = index
            response = await client.get(
                "/", headers={"Host": f"down{index}.example.com"}
            )
            assert response.status == 421
        named = [line for line in lines if line.startswith("Refused")]
        assert len(named) == supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR

        # The window is already due when the first report carries it, and the
        # backend that takes the report in logs its summary before dropping
        # the connection without any response byte. The console stamps the
        # failure of the exchange itself, so the wait ends only after the
        # exchange has failed here, whatever the notice's receipt then holds
        # the failure from naming the hostname again.
        clock[0] = 3700
        monkeypatch.setattr(supervisor, "BACKEND_PORT", dropping_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for _ in range(2000):
            if not answer["dropped"] and reporter._last_failure is not None:
                break
            await asyncio.sleep(0.01)
        assert not answer["dropped"]
        assert reporter._last_failure is not None

        # The backend becomes unreachable, and the outage outlasts the whole
        # span the console may keep re-carrying its unresolved sent copy,
        # with no acknowledgement of any kind in between and no refusal
        # arriving at the console: the local emission never runs, so the
        # stale copy waits in the slot alone.
        await dropping_backend.close()
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        clock[0] = 3700 + 2 * int(supervisor.host_policy.HOUR_SECONDS) + 60

        # The backend recovers past that span, and the worker's own retry of
        # the report the drop left pending reaches it: the slot drops the
        # stale sent copy before any report can carry it, on the same
        # retention span the backend pruned the window's ID on, so no
        # report carries a copy of the window, the backend folds nothing in
        # and logs no second summary of the lines it already paid, and the
        # take that follows the drop falls through to the recorder's own
        # window, which the outage long ago carried out.
        recovered_backend = TestClient(TestServer(backend))
        await recovered_backend.start_server()
        monkeypatch.setattr(supervisor, "BACKEND_PORT", recovered_backend.server.port)
        for _ in range(2000):
            if delivered:
                break
            await asyncio.sleep(0.01)
        assert delivered
        for form in delivered:
            assert "suppressed" not in form
            assert "suppressed_id" not in form
        for _ in range(6000):
            if not reporter.pending_reports():
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert reporter.pending_reports() == []

        # A later report carries no copy of the window either: the slot is
        # empty, and the recorder holds no window of its own.
        delivered.clear()
        clock[0] += 1
        response = await client.get("/", headers={"Host": "witness.example.com"})
        assert response.status == 421
        for _ in range(6000):
            if delivered:
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert "suppressed" not in delivered[0]
        assert "suppressed_id" not in delivered[0]

        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert console_summaries == []
        assert len(backend_summaries) == 1
        assert "suppressed 5 host-refusal log lines" in backend_summaries[0]
    finally:
        await client.close()
        if recovered_backend is not None:
            await recovered_backend.close()


@pytest.mark.asyncio
async def test_a_merged_window_completes_the_folded_id_and_a_restart_replay_folds_it_nowhere(
    tmp_path, monkeypatch, root_log, caplog
):
    """The backend holds a suppressed window of its own, opened before the
    one the console's outage opens, and the recovery's first acknowledged
    report carries the console's window over: the backend folds it into
    its own, the merged window's hour has already run, and the same report
    pays the one summary the combined window owes. The summary completes
    every ID the window counts, its own minted one and the folded-in one,
    so the acknowledgement names them both and the console drops the copy
    it holds of the folded window on the answer. A backend restart before
    the horizon empties the counted windows cannot make the pair count the
    folded lines again: the replay's report carries no copy of the window,
    the restarted backend folds nothing in, and no second summary of lines
    the first one already paid is logged anywhere."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend answers while the console refuses: the reported
        # hostnames spend the backend's hour's cap of lines and the last one
        # is held back, which opens the backend's own suppressed window and
        # mints its ID at its first held-back line.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for index in range(21):
            clock[0] = index
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        await settle()
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 1

        # The backend becomes unreachable, and this console spends its own
        # hour's cap of lines while it cannot be told, holding the rest back
        # into a window of its own, opened later than the backend's: the
        # line times the acknowledgements folded in have rolled out of the
        # hour by then, so the merged budget the answering backend left is
        # spent and rolled over.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        for index in range(25):
            clock[0] = 3700 + index
            response = await client.get(
                "/", headers={"Host": f"down{index}.example.com"}
            )
            assert response.status == 421
        named = [line for line in lines if line.startswith("Refused")]
        assert len(named) == supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR

        # The recovery lands past the backend window's hour: the first
        # acknowledged report carries the console's window, the backend
        # folds it into its own earlier one, and the merged window's hour
        # has already run, so the same report pays the one summary the
        # combined window owes, completing every ID the window counts.
        clock[0] = 4000
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        await settle()

        # The backend restarts, its memory of the window IDs gone, well
        # inside the span the counted windows were kept for: a refusal at
        # the console queues the replay's report, and the acknowledgement
        # after the merge has named the folded ID, so the console holds no
        # copy of the window and the report carries nothing of it. The
        # replay lands past the folded window's hour but inside the hour
        # the carry began in, so the restarted backend folds nothing in
        # and logs no second summary of the lines the first one paid.
        restarted = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
        monkeypatch.setattr(host_allowlist, "_refusals", restarted)
        delivered.clear()
        clock[0] = 7400
        response = await client.get("/", headers={"Host": "replay.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if delivered:
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert delivered
        assert "suppressed" not in delivered[0]
        assert "suppressed_id" not in delivered[0]
        assert "mirrored" not in delivered[0]
        assert "mirrored_id" not in delivered[0]
        for _ in range(6000):
            if not reporter.pending_reports():
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert reporter.pending_reports() == []

        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert console_summaries == []
        assert len(backend_summaries) == 1
        assert "suppressed 6 host-refusal log lines" in backend_summaries[0]
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_an_undue_aggregate_owns_its_folded_window_across_a_backend_restart(
    tmp_path, monkeypatch, root_log, caplog
):
    """The backend holds a suppressed window of its own, opened before the
    one the console's outage opens, and the recovery's first acknowledged
    report carries the console's window over: the backend folds it into
    its own, and the merged window's hour has not run yet, so the same
    report pays nothing and the answer carries the aggregate back, which
    the console mirrors. The answer resolves the carry as well: the
    aggregate it carries back already counts the folded window's lines,
    folded in before the answer was built, so the folded window belongs
    to the aggregate from the answer on and the console keeps no copy of
    its own beside the mirror. A backend restart before the aggregate's
    hour runs therefore cannot count the folded lines twice: the
    replay's report carries the mirror alone, the restarted backend
    folds the aggregate in counting the folded lines the one time the
    aggregate counts them, and the summary the hour finally runs to pays
    the six lines the pair held back, not the eleven a copy re-delivered
    beside the aggregate would have counted."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend answers while the console refuses: the reported
        # hostnames spend the backend's hour's cap of lines, one line each,
        # and the console writes none of its own.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR):
            clock[0] = index
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        await settle()

        # The cap's line times are still live, so one more refusal is held
        # back into the backend's own window, and the acknowledgement of
        # its report carries that window back to the console: the window's
        # hour has not begun to run yet.
        clock[0] = 3000
        response = await client.get("/", headers={"Host": "upward.example.com"})
        assert response.status == 421
        await settle()
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 1
        backend_window = held[2]

        # The backend becomes unreachable, and this console spends one line
        # of its own, because the line times the acknowledgements folded in
        # have rolled out of the hour by then, and holds the refusals that
        # follow it back into a window of its own.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        for index in range(6):
            clock[0] = 3700 + index
            response = await client.get("/", headers={"Host": "down.example.com"})
            assert response.status == 421
        named = [line for line in lines if line.startswith("Refused")]
        assert len(named) == 1

        # The recovery lands inside the aggregate's hour: the first
        # acknowledged report carries the console's window, the backend
        # folds it into its own earlier one, and the merged window is not
        # due yet, so nothing is paid and the answer carries the aggregate
        # back. The answer resolves the carry, and the aggregate it names
        # owns the folded window from then on: the console holds the mirror
        # of the aggregate and no copy of the folded window beside it.
        clock[0] = 5000
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        await settle()
        aggregated = recorder.hour_suppressed_window()
        assert aggregated is not None
        assert aggregated[0] == 6
        assert aggregated[2] == backend_window
        mirrored = reporter.mirrored_summary()
        assert mirrored is not None
        assert mirrored[0] == 6
        assert mirrored[2] == backend_window
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert console_summaries == []
        assert backend_summaries == []

        # The backend restarts, its memory of the window IDs gone, well
        # inside the hour the aggregate still has to run: a refusal at the
        # console queues the replay's report, which carries the mirror
        # alone, because the aggregate owns the folded window and no copy
        # of it waits in the slot to be counted beside the aggregate that
        # already counts it.
        restarted = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
        monkeypatch.setattr(host_allowlist, "_refusals", restarted)
        delivered.clear()
        clock[0] = 6100
        response = await client.get("/", headers={"Host": "replay.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if delivered:
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert delivered
        assert "suppressed" not in delivered[0]
        assert "suppressed_id" not in delivered[0]
        assert int(delivered[0]["mirrored"]) == 6
        assert delivered[0]["mirrored_id"] == backend_window
        for _ in range(6000):
            if not reporter.pending_reports():
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert reporter.pending_reports() == []

        # The restarted backend folded the mirror in, so its window counts
        # the folded lines the one time the aggregate counts them: the six
        # the pair held back, and not the eleven a copy re-delivered beside
        # the aggregate would have counted.
        merged = restarted.hour_suppressed_window()
        assert merged is not None
        assert merged[0] == 6
        assert merged[2] == backend_window

        # The aggregate's hour runs, and the restarted backend pays the one
        # summary the window owes, once, without the console ever naming a
        # summary of its own.
        clock[0] = 6700
        response = await client.get("/", headers={"Host": "witness.example.com"})
        assert response.status == 421
        for _ in range(6000):
            if not reporter.pending_reports():
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert reporter.pending_reports() == []

        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert console_summaries == []
        assert len(backend_summaries) == 1
        assert "suppressed 6 host-refusal log lines" in backend_summaries[0]
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_live_window_never_counts_its_own_mirror_twice(
    tmp_path, monkeypatch, root_log, caplog
):
    """The console mirrors the backend's live unpaid window, and the
    mirror is replayed once the counted record of the window's ID has aged
    out of the backend's retention while the window itself remains held:
    the fold refuses, because the ID belongs to the window the backend is
    still holding, so a live window can never count its own lines twice.
    The normal notice-route ordering holds as well: the mirror a report
    hands back to the backend that still holds its window, with the
    counted record young, folds nowhere, and the one summary the window
    owes counts the two lines it held back and not the four its own
    mirror re-delivered beside it would have counted."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def wait_for_delivery(host):
            for _ in range(2000):
                if any(form.get("host") == host for form in delivered):
                    return
                await asyncio.sleep(0.01)
            raise AssertionError("the report never landed")

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend cannot be told, and the console refuses one hostname
        # three times: it spends one line of its own and holds the other
        # two back into a window of its own.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        for _ in range(3):
            response = await client.get("/", headers={"Host": "down.example.com"})
            assert response.status == 421
        named = [line for line in lines if line.startswith("Refused")]
        assert len(named) == 1

        # The backend answers again: the first acknowledged report carries
        # the console's window, the backend folds it in under its ID, and
        # the answer carries the window back, which the console mirrors.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        await wait_for_delivery("down.example.com")
        await settle()
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 2
        backend_window = held[2]
        mirrored = reporter.mirrored_summary()
        assert mirrored is not None
        assert mirrored[0] == 2
        assert mirrored[2] == backend_window

        # A report lands while the window's hour is still running, and its
        # answer carries the window back again: the normal notice-route
        # ordering, in which the mirror handed back to the backend that
        # still holds its window folds nowhere, and the window still
        # counts the two lines it held back.
        clock[0] = 3599
        delivered.clear()
        response = await client.get("/", headers={"Host": "upward.example.com"})
        assert response.status == 421
        await wait_for_delivery("upward.example.com")
        await settle()
        refreshed = [
            form for form in delivered if form.get("host") == "upward.example.com"
        ]
        assert int(refreshed[0]["mirrored"]) == 2
        assert refreshed[0]["mirrored_id"] == backend_window
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 2
        mirrored = reporter.mirrored_summary()
        assert mirrored is not None
        assert mirrored[0] == 2
        assert mirrored[2] == backend_window

        # The backend cannot be told again, and the console spends a fresh
        # line of its own in a new hour: the next report carries that
        # line's time, and the route merges it before it folds the
        # mirrored window in, so the merge is the roll that prunes the
        # window's counted record out, expired by then, while the window
        # itself remains held.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        clock[0] = 7100
        response = await client.get("/", headers={"Host": "replay.example.com"})
        assert response.status == 421
        assert reporter.pending_reports() == ["replay.example.com"]

        # The recovery lands past the whole retention span the backend
        # kept the counted record for: the report carries the mirror, and
        # the fold of a window the backend still holds refuses, so the
        # one summary the window owes counts the two lines it held back
        # and not the four its own mirror would have counted beside them.
        clock[0] = 7201
        delivered.clear()
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        await wait_for_delivery("replay.example.com")
        await settle()
        replayed = [
            form for form in delivered if form.get("host") == "replay.example.com"
        ]
        assert int(replayed[0]["mirrored"]) == 2
        assert replayed[0]["mirrored_id"] == backend_window
        assert recorder.hour_suppressed_window() is None
        assert reporter.mirrored_summary() is None

        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert console_summaries == []
        assert len(backend_summaries) == 1
        assert "suppressed 2 host-refusal log lines" in backend_summaries[0]
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_backend_first_outage_keeps_the_pair_within_the_one_line_budget(
    tmp_path, monkeypatch, real_factory, root_log, caplog
):
    """The backend can be the layer that spends the hour: it answers the
    reports and writes the refusal lines itself, and then becomes
    unreachable. Every acknowledgement carries its spent hour back to the
    console, which folds the line times into its recorder as its own, so
    the console that keeps refusing names no further line and counts every
    one it holds back into the one window that comes due here: the pair
    stays on the one budget whichever layer spent it."""
    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    console_lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", console_lines.append)
    caplog.set_level(logging.INFO)
    from waitress.server import create_server

    from app import host_allowlist
    from app.app import waitress_server_options

    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    clock = [0]
    monkeypatch.setattr(
        host_allowlist,
        "_refusals",
        host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0]),
    )

    # The backend answers the reports over a real socket, the way the
    # supervisor sends them, with the real notice route.
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    server = create_server(
        real_factory,
        host="127.0.0.1",
        port=port,
        threads=4,
        **waitress_server_options(),
    )

    def serve():
        try:
            server.run()
        except OSError:
            pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    monkeypatch.setattr(supervisor, "BACKEND_PORT", port)
    monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend owns the lines while it answers, and spends the
        # hour's whole allowance on one per host. Each report is let to
        # land before the next refusal, with the clock moving a step for
        # it, so every line the backend spends has a time of its own the
        # way a real hour's do.
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR):
            response = await client.get(
                "/", headers={"Host": f"spent{index}.example.com"}
            )
            assert response.status == 421
            for _ in range(2000):
                if not reporter.pending_reports():
                    break
                clock[0] += 1
                await asyncio.sleep(0.005)
        await settle()
        backend_lines = [
            message for message in root_log.messages if "refused a request" in message
        ]
        assert len(backend_lines) == supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR
        assert [line for line in console_lines if line.startswith("Refused")] == []

        # The backend becomes unreachable, and the console keeps refusing
        # hosts: the budget the acknowledgements folded in is spent, so it
        # holds every further line back and opens its window here.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        for index in range(5):
            clock[0] = 3000 + index
            response = await client.get(
                "/", headers={"Host": f"late{index}.example.com"}
            )
            assert response.status == 421
        named = [line for line in console_lines if line.startswith("Refused")]
        assert named == []

        # The window's hour runs: the console, the only layer that can be
        # reached, reports the lines the pair held back, once.
        clock[0] = 6700
        response = await client.get("/", headers={"Host": "after.example.com"})
        assert response.status == 421
        console_summaries = [
            line for line in console_lines if line.startswith("Suppressed")
        ]
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(backend_lines) + len(named) == (
            supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR
        )
        assert console_summaries
        assert "Suppressed 5 host-refusal lines" in console_summaries[0]
        assert len(console_summaries) + len(backend_summaries) == 1
    finally:
        await client.close()
        server.close()
        thread.join(timeout=10)


def test_first_failed_notices_of_distinct_hosts_count_once_past_the_ceiling(
    monkeypatch,
):
    """A report that fails delivery leaves its hostname named nowhere else:
    the first failed notice of each distinct host the hour's cap holds back
    counts toward the summary window, the way the host's own held-back line
    would, and its later delivery retries do not count it again."""
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    clock = [0]
    reporter = supervisor._RefusalReporter(
        "/_supervisor/host_refusal", now=lambda: clock[0]
    )

    # An outage spends the hour's cap on per-host lines.
    for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR):
        assert reporter.note_line(f"early{index}.example.com") is True

    # The backend answers, and a longer roll of distinct hosts is refused
    # while it does: every one of their first notices fails its delivery.
    late = [f"late{index}.example.com" for index in range(25)]
    for host in late:
        assert reporter.report_due(host) is True
        reporter.report_failed(host)
    # A retry of an earlier host's notice fails too, and counts nothing.
    reporter.report_failed(late[0])

    assert reporter.take_summary() is None
    clock[0] += int(supervisor.host_policy.HOUR_SECONDS) + 1
    summary = reporter.take_summary()
    assert summary is not None
    assert summary[0] == len(late)
    assert lines == []


def test_a_pending_notices_first_failure_lives_as_long_as_the_notice(
    tmp_path, monkeypatch
):
    """Both hours' line budgets are spent and one unchanged pending notice
    is retried in each of them: the first failure counts one suppressed
    line in the hour it failed and none in the next, because its
    accounting lives exactly as long as the notice and not as long as an
    hour. The accounting resolves with the notice, at the acknowledgement
    that lands and at the pending queue's eviction alike, so a fresh
    notice of the same host in a later hour counts its own first failure
    again: the window holds one line per notice, however many hours the
    notice waits and however many times it is retried."""
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    clock = [0]
    reporter = supervisor._RefusalReporter(
        "/_supervisor/host_refusal", now=lambda: clock[0]
    )

    def spend_the_hours_cap(prefix):
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR):
            assert reporter.note_line(f"{prefix}{index}.example.com") is True

    def the_window_pays(count):
        assert reporter.take_summary() is None
        clock[0] += int(supervisor.host_policy.HOUR_SECONDS) + 1
        summary = reporter.take_summary()
        assert summary is not None
        assert summary[0] == count

    # The first hour's budget is spent, and one notice fails its first
    # delivery with the cap holding its line back: the first failure
    # counts one suppressed line.
    spend_the_hours_cap("early")
    assert reporter.report_due("down.example.com") is True
    reporter.report_failed("down.example.com")

    # The hour rolls, the second hour's budget is spent the same way, and
    # the same unchanged notice is retried: no new refusal has arrived, so
    # its first failure counts nothing in the new hour, and the window it
    # opened pays the one line it counts.
    clock[0] = int(supervisor.host_policy.HOUR_SECONDS) + 1
    spend_the_hours_cap("late")
    reporter.report_failed("down.example.com")
    the_window_pays(1)
    assert lines == []

    # The backend acknowledges the notice: the accounting resolves with it,
    # and a fresh notice of the same host in a later hour counts its own
    # first failure again, its own retries counting nothing.
    clock[0] += 1
    reporter.report_sent("down.example.com")
    clock[0] = 3 * int(supervisor.host_policy.HOUR_SECONDS) + 3
    spend_the_hours_cap("third")
    assert reporter.report_due("down.example.com") is True
    reporter.report_failed("down.example.com")
    reporter.report_failed("down.example.com")
    the_window_pays(1)

    # The pending queue's eviction resolves the notice it drops the same
    # way: a roll of newer names pushes the waiting notice out, and a
    # fresh notice of the same host in a later hour counts its own first
    # failure again.
    for index in range(supervisor.host_policy.REFUSED_HOSTS_LIMIT):
        assert reporter.report_due(f"newer{index}.example.com") is True
    assert "down.example.com" not in reporter.pending_reports()
    clock[0] = 4 * int(supervisor.host_policy.HOUR_SECONDS) + 4
    spend_the_hours_cap("fourth")
    assert reporter.report_due("down.example.com") is True
    reporter.report_failed("down.example.com")
    the_window_pays(1)
    assert lines == []


class _CountingWake:
    """The reporter's wake event, counting the delivery worker's turns: the
    worker clears the event once per turn, so its clear count is the turn
    count."""

    def __init__(self, inner):
        self._inner = inner
        self.turns = 0

    def clear(self):
        self.turns += 1
        self._inner.clear()

    def set(self):
        self._inner.set()

    async def wait(self):
        await self._inner.wait()


def _count_worker_turns(reporter):
    """Swap the reporter's wake event for one that counts the worker's turns."""
    counting = _CountingWake(reporter._wake)
    reporter._wake = counting
    return counting


async def _run_the_worker_for_a_second(reporter):
    """Run the delivery worker for a second and return how many turns it
    took, counted on its wake event."""
    counting = _count_worker_turns(reporter)
    task = asyncio.create_task(supervisor._drain_refusal_notices(reporter))
    try:
        await asyncio.sleep(1)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    return counting.turns


@pytest.mark.asyncio
async def test_the_delivery_worker_does_not_spin_while_the_backend_is_down(monkeypatch):
    """One way the worker's wait computed to zero: the backend went down
    after a failed delivery, and the pending report is past its retry pace,
    so the paces alone read as no wait at all. While the port is unset the
    worker waits on its wake event, which readiness sets, so it takes a
    handful of turns over a second and not a spin at a full core for as long
    as the backend stays down."""
    monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
    monkeypatch.setattr(supervisor, "BACKEND_TOKEN", None)
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    clock = [0]
    reporter = supervisor._RefusalReporter(
        "/_supervisor/host_refusal", now=lambda: clock[0]
    )
    assert reporter.report_due("down.example.com") is True
    assert reporter.take_due_report() == "down.example.com"
    reporter.report_failed("down.example.com")
    clock[0] = 120  # past the retry pace, with the port unset

    turns = await _run_the_worker_for_a_second(reporter)
    assert 1 <= turns <= 5


@pytest.mark.asyncio
async def test_the_delivery_worker_does_not_spin_while_the_hours_bound_is_spent(
    monkeypatch,
):
    """The other way: the hour's reporting bound is spent and a pending
    report is past its retry pace, so its overdue pace shortened the wait to
    nothing while the bound held every delivery back for up to the rest of
    the hour. The worker waits for the oldest acknowledged report to roll
    out of the hour instead, whatever the paces say."""
    # A port nothing answers, and nothing is ever sent to: the spent bound
    # holds every delivery back.
    monkeypatch.setattr(supervisor, "BACKEND_PORT", 1)
    monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    clock = [0]
    reporter = supervisor._RefusalReporter(
        "/_supervisor/host_refusal", now=lambda: clock[0]
    )
    # The bound is spent by acknowledged deliveries, one report each.
    for index in range(supervisor.REPORTS_PER_HOUR):
        assert reporter.report_due(f"h{index}.example.com") is True
        assert reporter.take_due_report() == f"h{index}.example.com"
        reporter.report_sent(f"h{index}.example.com")
    # One more hostname was attempted and not acknowledged, and its retry
    # pace has since run out.
    assert reporter.report_due("late.example.com") is True
    reporter.report_failed("late.example.com")
    clock[0] = 120

    turns = await _run_the_worker_for_a_second(reporter)
    assert 1 <= turns <= 5


def test_a_notice_delivered_late_displaces_no_genuinely_newer_refusal(
    real_factory, monkeypatch
):
    """A refusal whose report arrives late carries the refusal's own time,
    in the line the console spent for it and in the set of the newest
    refused names: the record must hold that time and not the delivery's,
    and its bound must drop the oldest refusal by its own stamp. A notice
    however late is therefore the oldest news its report carries: it
    displaces no genuinely newer refusal, and the record keeps reflecting
    the newest refusals whichever layer saw them and however late their
    reports landed."""
    from app import host_allowlist

    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "supervisor-token")
    clock = [200]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    client = real_factory.test_client()
    headers = {
        "Host": "127.0.0.1:6767",
        "X-Bazarr-Supervisor-Token": "supervisor-token",
    }

    limit = supervisor.host_policy.REFUSED_HOSTS_LIMIT
    newer = [f"h{index}.example.com" for index in range(limit)]
    stamps = [str(100.0 + index) for index in range(limit)]

    # The report of one of the fifty genuinely newer refusals, refused at
    # 100 through 149 and named in the set the report carries the way every
    # report of the burst carries the newest names.
    report = client.post(
        "/_supervisor/host_refusal",
        headers=headers,
        data={
            "host": newer[0],
            "recent": ",".join(newer),
            "recent_at": ",".join(stamps),
        },
    )
    assert report.status_code == 204
    assert sorted(recorder.recent(supervisor.host_policy.DAY_SECONDS)) == sorted(newer)

    # The delayed notice: a refusal at 50 whose report lands at 200, within
    # the hour of the line the console spent for it, so it carries the
    # refusal's own time and the newest names, which the fifty newer
    # refusals have evicted it from.
    report = client.post(
        "/_supervisor/host_refusal",
        headers=headers,
        data={
            "host": "late.example.com",
            "logged": "50",
            "recent": ",".join(newer),
            "recent_at": ",".join(stamps),
        },
    )
    assert report.status_code == 204

    # The record keeps the fifty genuinely newer refusals and ranks them by
    # their own stamps, the newest first: the delayed notice is the oldest
    # news its report carried, so the bound drops it and not one of the
    # names a genuinely newer refusal named.
    recorded = recorder.recent(supervisor.host_policy.DAY_SECONDS)
    assert "late.example.com" not in recorded
    assert recorded == list(reversed(newer))


@pytest.mark.asyncio
async def test_a_restarted_backend_is_told_the_unpaid_aggregate_after_its_hour(
    tmp_path, monkeypatch, root_log, caplog
):
    """The backend holds an aggregate window the answer carried back, which
    the console mirrors, and the aggregate's hour runs while the backend
    cannot be told: the mirror is the only record the six held-back lines
    have left, so it is kept until an answer reconciles their payment and
    not dropped by the hour it was waiting on, nor by the whole retention
    span since the answer that carried it back. A backend that restarts
    before the summary is paid is told again however late the next report
    arrives, past that whole span: the replay folds the aggregate in, the
    restarted backend pays the one summary the window owes, and the
    acknowledgement completes the window's ID, so the pair counts the six
    lines exactly once and the console drops the mirror on the answer."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend answers while the console refuses: the reported
        # hostnames spend the backend's hour's cap of lines, one line each,
        # and the console writes none of its own.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR):
            clock[0] = index
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        await settle()

        # One more refusal is held back into the backend's own window, and
        # the acknowledgement of its report carries that window back: the
        # window's hour has not begun to run yet.
        clock[0] = 3000
        response = await client.get("/", headers={"Host": "upward.example.com"})
        assert response.status == 421
        await settle()
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 1
        backend_window = held[2]

        # The backend becomes unreachable, and this console spends one line
        # of its own and holds the refusals that follow it back into a
        # window of its own.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        for index in range(6):
            clock[0] = 3700 + index
            response = await client.get("/", headers={"Host": "down.example.com"})
            assert response.status == 421
        named = [line for line in lines if line.startswith("Refused")]
        assert len(named) == 1

        # The recovery lands inside the aggregate's hour: the first
        # acknowledged report carries the console's window, the backend
        # folds it into its own earlier one, and the answer carries the
        # aggregate back, which the console mirrors.
        clock[0] = 5000
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        await settle()
        aggregated = recorder.hour_suppressed_window()
        assert aggregated is not None
        assert aggregated[0] == 6
        assert aggregated[2] == backend_window
        mirrored = reporter.mirrored_summary()
        assert mirrored is not None
        assert mirrored[0] == 6
        assert mirrored[2] == backend_window

        # The backend restarts, its memory of the window IDs gone, and the
        # aggregate's hour has already run: the replay's report carries the
        # mirror past the hour it had left and past the whole retention span
        # since the answer that carried the aggregate back, because the
        # mirror is the only record the six held-back lines have left and
        # only an answer that reconciles their payment may drop it.
        restarted = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
        monkeypatch.setattr(host_allowlist, "_refusals", restarted)
        delivered.clear()
        clock[0] = 12300
        response = await client.get("/", headers={"Host": "replay.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if delivered:
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert delivered
        assert "mirrored" in delivered[0]
        assert int(delivered[0]["mirrored"]) == 6
        assert delivered[0]["mirrored_id"] == backend_window
        for _ in range(6000):
            if not reporter.pending_reports():
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert reporter.pending_reports() == []

        # The restarted backend folded the aggregate in and its hour has
        # run, so the same report pays the one summary the window owes and
        # the acknowledgement completes the window's ID: the console drops
        # the mirror on the answer, and the aggregate is counted once.
        assert restarted.hour_suppressed_window() is None
        assert reporter.mirrored_summary() is None

        # A later refusal reports again, and its report carries no copy of
        # the paid window: no second summary of the six lines is logged
        # anywhere.
        delivered.clear()
        clock[0] = 12350
        response = await client.get("/", headers={"Host": "witness.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if delivered:
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert delivered
        assert "mirrored" not in delivered[0]
        for _ in range(6000):
            if not reporter.pending_reports():
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert reporter.pending_reports() == []

        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert console_summaries == []
        assert len(backend_summaries) == 1
        assert "suppressed 6 host-refusal log lines" in backend_summaries[0]
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_pending_notice_keeps_its_refusal_time_when_the_newest_names_and_the_line_expire(
    tmp_path, monkeypatch
):
    """A report no backend acknowledged waits with the time of the refusal
    it reports on, beside its retry bookkeeping and independently of every
    other record of the refusal: the newest-refused set is bounded, and a
    roll of fifty newer names rolls a waiting hostname out of it, while the
    line the console spent for that hostname is kept for its hour alone.
    The report that finally lands carries that retained time, so the
    backend's record holds when the refusal happened and not when its
    notice was delivered: the delayed notice is the oldest news its report
    carries, displaces no genuinely newer refusal, and the names the newer
    refusals named stay in the record."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append((clock[0], form))
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # Fifty hostnames are refused while the backend answers, so each is
        # reported and acknowledged: they spend the hour's reporting bound
        # and hold their places in the newest-refused set.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for index in range(supervisor.host_policy.REFUSED_HOSTS_LIMIT):
            clock[0] = index
            response = await client.get(
                "/", headers={"Host": f"seen{index}.example.com"}
            )
            assert response.status == 421
        await settle()

        # The backend cannot be reached, and one hostname is refused while
        # it cannot: its notice waits, and the console spends a line for it
        # that is kept for its hour alone.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        clock[0] = 10
        response = await client.get("/", headers={"Host": "late.example.com"})
        assert response.status == 421
        assert reporter.pending_reports() == ["late.example.com"]

        # The fifty acknowledged names are refused again while the backend
        # stays unreachable: their reports are skipped, because they were
        # acknowledged within the hour, but every refusal refreshes the
        # newest-refused set, and the fiftieth rolls the waiting hostname
        # out of it.
        for index in range(supervisor.host_policy.REFUSED_HOSTS_LIMIT):
            clock[0] = 11 + index
            response = await client.get(
                "/", headers={"Host": f"seen{index}.example.com"}
            )
            assert response.status == 421
        assert reporter.pending_reports() == ["late.example.com"]
        assert [
            name
            for name, _stamp in reporter.recent_refusals()
            if name == "late.example.com"
        ] == []

        # The backend answers again past every hour the refusal knew: a new
        # refusal wakes the worker, the waiting notice is delivered first,
        # and its report is past the recent set that rolled it out, past
        # the line the console spent for it and past the reporting bound
        # the fifty acknowledged names spent.
        clock[0] = 3700
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        response = await client.get("/", headers={"Host": "witness.example.com"})
        assert response.status == 421
        await settle()

        notices = [
            form for _at, form in delivered if form.get("host") == "late.example.com"
        ]
        assert notices
        # The notice carried the refusal's own time, independently of the
        # recent names and the line history.
        assert float(notices[0]["refused_at"]) == 10
        assert "logged" not in notices[0]

        # The record holds that time and not the delivery's: the delayed
        # notice is the oldest news its report carried, so the bound drops
        # it and keeps every genuinely newer name.
        recorded = recorder.recent(supervisor.host_policy.DAY_SECONDS)
        assert "late.example.com" not in recorded
        assert "witness.example.com" in recorded
        assert len([name for name in recorded if name.startswith("seen")]) == (
            supervisor.host_policy.REFUSED_HOSTS_LIMIT - 1
        )
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_mirror_whose_completion_acknowledgement_was_lost_produces_no_second_summary(
    tmp_path, monkeypatch, root_log, caplog
):
    """The console keeps the window an acknowledgement carried back until
    an answer reconciles its payment, past the whole retention span of
    silence since the answer that carried it, and the backend keeps the
    completion record of a paid window, renewing its lease on every replay
    that reaches it: a copy the console can still carry meets a backend
    that still remembers paying it. A payment whose acknowledgement is
    lost is therefore refused by the completion record however long the
    silence runs, and the answer that finally lands names the window
    completed, so the console drops the mirror on it: the retries of the
    one notice account its refusal nowhere again, within the hour or
    across it, so the answer carries no window back and the six refusals
    the window counts are summarized once, by the one line that paid
    them."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    acknowledged = [True]
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            result = host_allowlist.front_refusal_notice(config=config)
        return result

    async def notice(request):
        form = dict(await request.post())
        delivered.append((clock[0], form))
        _body, _status, headers = deliver(form)
        if _status != 204 or not acknowledged[0]:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")

        # The backend spends its hour's cap of lines while it answers.
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR):
            clock[0] = index
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        await settle()

        # Six more refusals are held back into the backend's own window, and
        # every acknowledgement of their reports carries that window back:
        # the console holds its mirror of it.
        for index in range(6):
            clock[0] = 20 + index
            response = await client.get(
                "/", headers={"Host": f"held{index}.example.com"}
            )
            assert response.status == 421
        await settle()
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 6
        backend_window = held[2]
        mirrored = reporter.mirrored_summary()
        assert mirrored is not None
        assert mirrored[0] == 6
        assert mirrored[2] == backend_window

        # The window's hour runs, and the next report that lands pays the
        # one summary it owes: the answer that would have told the console
        # the payment is lost, and the report that paid stays pending.
        clock[0] = 3621
        acknowledged[0] = False
        response = await client.get("/", headers={"Host": "payer.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if any(form.get("host") == "payer.example.com" for _at, form in delivered):
                break
            await asyncio.sleep(0.01)
        assert any(form.get("host") == "payer.example.com" for _at, form in delivered)
        summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(summaries) == 1
        assert "suppressed 6 host-refusal log lines" in summaries[0]

        # A replay lands past the span the backend remembers counting the
        # window in, while the console still holds its mirror: the
        # window's ID is still on the backend's lists, so the fold refuses,
        # the pair still owes the window nothing, and the lost answer keeps
        # the mirror held for however long the silence runs.
        clock[0] = 7222
        for _ in range(2000):
            if any(
                at >= 7222
                for at, form in delivered
                if form.get("host") == "payer.example.com"
            ):
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert any(
            at >= 7222
            for at, form in delivered
            if form.get("host") == "payer.example.com"
        )
        summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(summaries) == 1

        # The last replay lands past the whole retention span both sides
        # share, measured from the answer that carried the window back,
        # while the console still holds its mirror: the copy is kept until
        # an answer reconciles its payment, and the completion record the
        # payment left, reached once the counted record's own lease ran
        # out, refuses the fold and renews its lease on the arrival. The
        # acknowledged answer carries no window back and names the window
        # completed, so the console drops the mirror on it: the retries of
        # the one notice account its refusal nowhere again, within the
        # hour or across it, and the six refusals are still summarized
        # once.
        clock[0] = 9000
        acknowledged[0] = True
        delivered.clear()
        await settle()
        replayed = [
            form for _at, form in delivered if form.get("host") == "payer.example.com"
        ]
        assert replayed
        assert int(replayed[0]["mirrored"]) == 6
        assert replayed[0]["mirrored_id"] == backend_window
        assert reporter.mirrored_summary() is None
        summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(summaries) == 1
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert console_summaries == []
    finally:
        await client.close()
        await answering_backend.close()


def test_a_notice_evicted_while_its_delivery_waited_leaves_no_orphan_mark(
    tmp_path, monkeypatch
):
    """The pending queue can evict a waiting hostname while the delivery of
    its own notice is still awaiting its response, and the failure that
    eventually arrives then belongs to a notice the queue has already
    resolved. The failure still names the hostname and counts its own line,
    but the first-failure mark it counts must not outlive the notice it was
    counted for: no pending queue will ever resolve a mark left by an
    evicted notice, and the orphan would swallow the first failure of a
    genuinely fresh notice of the same host. Two distinct failed notices
    count two suppressed lines, one each, however closely the second follows
    the first."""
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    clock = [0]
    reporter = supervisor._RefusalReporter(
        "/_supervisor/host_refusal", now=lambda: clock[0]
    )

    # An outage spends the hour's cap of lines, so the first failure of any
    # notice that follows is held back into the summary window.
    for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR):
        assert reporter.note_line(f"early{index}.example.com") is True

    # The delivery of one notice is taken, and a roll of fifty newer notices
    # evicts it from the pending queue while that delivery still awaits its
    # response: the eviction resolves the notice's first-failure accounting
    # with the notice itself.
    stale = "stale.example.com"
    assert reporter.report_due(stale) is True
    assert reporter.take_due_report() == stale
    for index in range(supervisor.host_policy.REFUSED_HOSTS_LIMIT):
        assert reporter.report_due(f"newer{index}.example.com") is True
    assert stale not in reporter.pending_reports()

    # The delivery fails after its notice is gone: the failure's line is
    # still accounted, but the mark it counts resolves with the notice it
    # belonged to, and no orphan survives it.
    reporter.report_failed(stale)

    # A genuinely fresh notice of the same host fails its own first delivery,
    # and counts its own first failure anew.
    assert reporter.report_due(stale) is True
    reporter.report_failed(stale)

    assert reporter.take_summary() is None
    clock[0] += int(supervisor.host_policy.HOUR_SECONDS) + 1
    summary = reporter.take_summary()
    assert summary is not None
    assert summary[0] == 2
    assert lines == []


@pytest.mark.asyncio
async def test_a_mirror_past_the_completion_expiry_never_folds_its_paid_window_in(
    tmp_path, monkeypatch, root_log, caplog
):
    """The backend pays the mirrored window's summary during a report whose
    answer is lost, and the pair then falls silent past the whole span the
    backend remembers a paid window's ID: the delivery that paid reached the
    backend past the window's hour, so the console knows the payment and
    drops its copy before any report can carry it to a backend that no
    longer remembers making it. The replay folds nothing in, the pair keeps
    the one summary the window owes, and the six refusals are summarized
    once, by the one line that paid them."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    acknowledged = [True]
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append((clock[0], form))
        _body, _status, headers = deliver(form)
        if _status != 204 or not acknowledged[0]:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")

        # The backend spends its hour's cap of lines while it answers.
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR):
            clock[0] = index
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        await settle()

        # Six more refusals are held back into the backend's own window, and
        # every acknowledgement of their reports carries that window back:
        # the console holds its mirror of it.
        for index in range(6):
            clock[0] = 20 + index
            response = await client.get(
                "/", headers={"Host": f"held{index}.example.com"}
            )
            assert response.status == 421
        await settle()
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 6
        backend_window = held[2]
        mirrored = reporter.mirrored_summary()
        assert mirrored is not None
        assert mirrored[0] == 6
        assert mirrored[2] == backend_window

        # The window's hour runs, and the next report that lands pays the one
        # summary it owes: the answer that would have told the console the
        # payment is lost, and the report that paid stays pending. The console
        # stamps the failure of the exchange here, which is also the moment
        # the delivery's reach past the window's hour is known.
        clock[0] = 3625
        acknowledged[0] = False
        response = await client.get("/", headers={"Host": "payer.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if reporter._last_failure is not None:
                break
            await asyncio.sleep(0.01)
        assert reporter._last_failure is not None
        summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(summaries) == 1
        assert "suppressed 6 host-refusal log lines" in summaries[0]

        # The backend becomes unreachable, and the silence outlasts the whole
        # span it could remember the window paid for: the pending retries
        # never reach it, so the completion record ages out unseen while the
        # console still holds the paid copy.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        clock[0] = (
            3625
            + int(supervisor.host_policy.HOUR_SECONDS)
            + int(supervisor.host_policy.CARRY_RETENTION_SECONDS)
            + 60
        )

        # The recovery lands past that whole span, and the replay of the
        # pending notice carries no copy of the paid window: the console
        # knows the payment, and the pair keeps the one summary the window
        # owes instead of folding its lines into a backend that forgot
        # paying them.
        acknowledged[0] = True
        delivered.clear()
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        for _ in range(2000):
            if delivered:
                break
            await asyncio.sleep(0.01)
        assert delivered
        assert "mirrored" not in delivered[0][1]
        assert "mirrored_id" not in delivered[0][1]
        await settle()
        assert reporter.mirrored_summary() is None

        summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(summaries) == 1
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert console_summaries == []
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_restarted_backend_never_folds_a_mirror_whose_payment_already_reached_it(
    tmp_path, monkeypatch, root_log, caplog
):
    """The backend pays the mirrored window's summary during a report whose
    answer is lost, and the backend then restarts before any
    acknowledgement lands: the restarted backend remembers nothing of the
    payment, so the pair's one record of it is the console's own knowledge,
    the delivery that reached the backend past the window's hour. The
    readiness poll hands the reporter its queue back with the backend's
    fresh memory, and the console drops the paid copy with it, because a
    fresh backend would fold the window in as one it has never seen and
    log a second summary of lines the lost backend already paid. The
    replay folds nothing in, and the six refusals are summarized once."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    acknowledged = [True]
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append((clock[0], form))
        _body, _status, headers = deliver(form)
        if _status != 204 or not acknowledged[0]:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")

        # The backend spends its hour's cap of lines while it answers, and
        # six more refusals are held back into its own window, which every
        # acknowledgement carries back: the console holds its mirror of it.
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR):
            clock[0] = index
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        await settle()
        for index in range(6):
            clock[0] = 20 + index
            response = await client.get(
                "/", headers={"Host": f"held{index}.example.com"}
            )
            assert response.status == 421
        await settle()
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 6
        backend_window = held[2]
        mirrored = reporter.mirrored_summary()
        assert mirrored is not None
        assert mirrored[0] == 6
        assert mirrored[2] == backend_window

        # The window's hour runs, and the next report that lands pays the one
        # summary it owes: the answer that would have told the console the
        # payment is lost, and the report that paid stays pending.
        clock[0] = 3625
        acknowledged[0] = False
        response = await client.get("/", headers={"Host": "payer.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if reporter._last_failure is not None:
                break
            await asyncio.sleep(0.01)
        assert reporter._last_failure is not None
        summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(summaries) == 1
        assert "suppressed 6 host-refusal log lines" in summaries[0]

        # The backend restarts, its memory of the window IDs and of the
        # payment gone: the readiness poll finds the new one answering as
        # this supervisor's own and hands the reporter its queue back, the
        # way it does at every launch, and the console drops the paid copy
        # with it, while an unpaid mirror would stay for the fresh backend.
        restarted = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
        monkeypatch.setattr(host_allowlist, "_refusals", restarted)
        clock[0] = 3700
        reporter.ready_to_deliver()
        acknowledged[0] = True
        delivered.clear()
        for _ in range(2000):
            if delivered:
                break
            await asyncio.sleep(0.01)
        assert delivered
        assert "mirrored" not in delivered[0][1]
        assert "mirrored_id" not in delivered[0][1]
        await settle()
        assert reporter.mirrored_summary() is None

        # The replay folded nothing into the restarted backend, so the six
        # refusals are still summarized once, by the one line the lost
        # backend paid.
        summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(summaries) == 1
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert console_summaries == []
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_delivery_failing_after_readiness_never_hands_the_fresh_backend_its_mirror(
    tmp_path, monkeypatch, root_log, caplog
):
    """The backend holds a window the console mirrors, and a report whose
    answer is still unresolved pays that window's summary and then watches
    the backend it reached get swapped for a fresh one, the way the
    readiness poll finds one after a restart. The old delivery's reach
    vouches for the backend its request went to and not for the one that
    answered since, so the mirror it could have marked paid is dropped
    with the swap instead of carried on to a backend that holds no record
    of the payment and would fold the six lines in a second time: the
    pair keeps the one summary the old backend paid, and the fresh
    backend summarizes them once."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)
    holding = [False]
    release = asyncio.Event()

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append((clock[0], form))
        _body, _status, headers = deliver(form)
        if holding[0]:
            # The answer this delivery waits on stays unresolved while the
            # backend it reached is swapped for a fresh one.
            holding[0] = False
            await release.wait()
            return web.Response(status=503)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend spends its hour's cap of lines while it answers, and
        # six more refusals are held back into its own window, which every
        # acknowledgement carries back: the console holds its mirror of it.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR):
            clock[0] = index
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        await settle()
        for index in range(6):
            clock[0] = 20 + index
            response = await client.get(
                "/", headers={"Host": f"held{index}.example.com"}
            )
            assert response.status == 421
        await settle()
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 6
        backend_window = held[2]
        mirrored = reporter.mirrored_summary()
        assert mirrored is not None
        assert mirrored[0] == 6
        assert mirrored[2] == backend_window

        # The window's hour runs, and the report that reaches the backend
        # pays the one summary it owes. Its answer is held unresolved, and
        # while it is held the backend is swapped for a fresh one, the way
        # the readiness poll finds one after a restart.
        clock[0] = 3625
        holding[0] = True
        response = await client.get("/", headers={"Host": "payer.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if any(
                "suppressed 6 host-refusal log lines" in message
                for message in root_log.messages
            ):
                break
            await asyncio.sleep(0.01)
        assert any(
            "suppressed 6 host-refusal log lines" in message
            for message in root_log.messages
        )
        restarted = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
        monkeypatch.setattr(host_allowlist, "_refusals", restarted)
        reporter.ready_to_deliver()

        # The held answer comes back a failure. The delivery reached the
        # backend that has since been swapped out, past the mirrored
        # window's hour, and its payment vouches for that backend alone:
        # the fresh one never hears of the six lines again.
        release.set()
        for _ in range(2000):
            if reporter._last_failure is not None:
                break
            await asyncio.sleep(0.01)
        assert reporter._last_failure is not None
        delivered.clear()
        await settle()
        replays = [
            form for _at, form in delivered if form.get("host") == "payer.example.com"
        ]
        assert replays
        assert "mirrored" not in replays[0]
        assert "mirrored_id" not in replays[0]
        assert reporter.mirrored_summary() is None

        # The six held-back refusals are summarized once, by the line the
        # old backend paid, and nowhere again.
        summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(summaries) == 1
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert console_summaries == []
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_stale_acknowledgement_after_readiness_leaves_the_notice_for_the_fresh_backend(
    tmp_path, monkeypatch, root_log, caplog
):
    """A backend can answer after readiness has sworn its replacement in: a
    delivery whose acknowledgement arrives then was taken for a backend that
    is gone, and the fresh one was told nothing. The acknowledgement resolves
    the delivery without cooling the hostname down and without spending the
    hour's reporting bound, because neither counts for a backend that never
    received the report: the notice keeps its place, is due at once the way
    readiness makes everything due, and the fresh backend is told, records
    the hostname and acknowledges it in its own right."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)
    holding = [False]
    release = asyncio.Event()

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append((clock[0], form))
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        if holding[0]:
            # The backend takes the report in and holds its acknowledgement
            # while it is swapped for a fresh one.
            holding[0] = False
            await release.wait()
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend answers, the hostname is refused and its report is
        # taken: the backend records it and holds the acknowledgement.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        clock[0] = 0
        holding[0] = True
        response = await client.get("/", headers={"Host": "swapped.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if delivered:
                break
            await asyncio.sleep(0.01)
        assert delivered
        assert recorder.recent(supervisor.host_policy.DAY_SECONDS) == [
            "swapped.example.com"
        ]

        # The backend restarts, and the readiness that finds the fresh one
        # swears it in while the acknowledgement is still unresolved.
        restarted = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
        monkeypatch.setattr(host_allowlist, "_refusals", restarted)
        reporter.ready_to_deliver()
        delivered.clear()

        # The held acknowledgement lands, from the generation that is gone:
        # the fresh backend was told nothing, so the notice keeps its place
        # and the next delivery tells the fresh backend, which records the
        # hostname and acknowledges it in its own right.
        release.set()
        await settle()
        replays = [
            form for _at, form in delivered if form.get("host") == "swapped.example.com"
        ]
        assert replays
        assert "swapped.example.com" in restarted.recent(
            supervisor.host_policy.DAY_SECONDS
        )
        assert reporter.pending_reports() == []

        # The pair's shared line budget names the hostname once for the
        # hour: the gone generation's line wrote it, and the fresh
        # backend's own record names it again with no second line, its
        # held-back line counted into the window of its own record, while
        # the console wrote no line of its own and counted nothing.
        backend_lines = [
            message for message in root_log.messages if "refused a request" in message
        ]
        assert len(backend_lines) == 1
        held = restarted.hour_suppressed_window()
        assert held is not None
        assert held[0] == 1
        assert [line for line in lines if line.startswith("Refused")] == []
        assert reporter._lines.hour_suppressed_window() is None

        # The cooldown that holds the hostname back is the fresh backend's
        # own acknowledgement.
        assert reporter.report_due("swapped.example.com") is False
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_stale_acknowledgement_after_an_eviction_leaves_the_fresh_notice_pending(
    tmp_path, monkeypatch, root_log, caplog
):
    """A delivery can wait for its acknowledgement while the pending queue
    evicts its notice and a fresh refusal of the same hostname queues a
    new one: the answer that eventually lands spoke for a notice that is
    gone, and the fresh one carries a refusal the backend it answered was
    never told about. The acknowledgement is matched against the identity
    of the notice the delivery really carried, so it resolves that
    delivery alone: the fresh notice keeps its place and is due at once,
    the hostname's cooldown is not started by an answer an hour's worth
    of news older than the fresh refusal, and the next delivery tells
    the backend, records the fresh refusal and acknowledges it in its
    own right."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    monkeypatch.setattr(supervisor.host_policy, "REFUSED_HOSTS_LIMIT", 3)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)
    holding = [False]
    release = asyncio.Event()

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        if holding[0]:
            # The backend takes the report in and holds its acknowledgement
            # while the pending queue evicts the notice it was taken for.
            holding[0] = False
            await release.wait()
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend answers, and the hostname is refused and its report
        # taken: the backend records it and holds the acknowledgement.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        clock[0] = 0
        holding[0] = True
        response = await client.get("/", headers={"Host": "evicted.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if delivered:
                break
            await asyncio.sleep(0.01)
        assert delivered

        # Refusals of three newer names evict the notice whose delivery is
        # still waiting for the answer, and a fresh refusal of the hostname
        # queues a new notice in its place, one the backend was told nothing
        # about. The queue's bound here is three, the eviction the row is
        # about.
        for index in range(3):
            clock[0] = 1 + index
            response = await client.get(
                "/", headers={"Host": f"newer{index}.example.com"}
            )
            assert response.status == 421
        clock[0] = 10
        response = await client.get("/", headers={"Host": "evicted.example.com"})
        assert response.status == 421
        assert reporter.pending_reports() == [
            "newer1.example.com",
            "newer2.example.com",
            "evicted.example.com",
        ]

        # The held acknowledgement lands, for the notice the queue evicted:
        # the delivery it answered is resolved alone, and the fresh notice
        # keeps its place and is due at once, because the backend was never
        # told about the refusal it carries.
        delivered.clear()
        release.set()
        for _ in range(2000):
            if any(form.get("host") == "evicted.example.com" for form in delivered):
                break
            await asyncio.sleep(0.01)
        retried = [
            form for form in delivered if form.get("host") == "evicted.example.com"
        ]
        assert retried
        assert float(retried[0]["refused_at"]) == 10
        await settle()
        assert reporter.pending_reports() == []

        # The cooldown that holds the hostname back is the fresh backend's
        # own acknowledgement of the notice that carried the fresh refusal:
        # the answer the queue outlived resolved itself alone. The console
        # wrote no line of its own anywhere in the row, and the repeat the
        # probe carries is held back by the pace of the line the pair's
        # backend already logged for the hostname, so no layer names the
        # refusal twice.
        assert reporter.report_due("evicted.example.com") is False
        assert [line for line in lines if line.startswith("Refused")] == []
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_failure_landing_past_the_payment_deadline_marks_no_unpaid_mirror_paid(
    tmp_path, monkeypatch, root_log, caplog
):
    """The mirror the console holds is owed its summary by whichever
    backend holds the window, and the delivery that could pay it decides
    nothing on its own: the backend pays at the arrival, so a report it
    processed before the window's hour had run, whose answer fails only
    after the hour, paid nothing. A failure landing past the payment
    deadline cannot mark the unacknowledged copy paid, or the readiness
    that follows discards the six unpaid lines and no layer summarizes
    them: the mirror keeps its place for the fresh backend, which folds
    it in and pays the one summary the window owes."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)
    fail_clock = [None]

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append((clock[0], form))
        _body, _status, headers = deliver(form)
        if fail_clock[0] is not None:
            # The backend processed this report before its window's hour
            # had run, and only its answer fails, past the hour.
            clock[0] = fail_clock[0]
            fail_clock[0] = None
            return web.Response(status=503)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend spends its hour's cap of lines while it answers, and
        # six more refusals are held back into its own window, which every
        # acknowledgement carries back: the console holds its mirror of it.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR):
            clock[0] = index
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        await settle()
        for index in range(6):
            clock[0] = 20 + index
            response = await client.get(
                "/", headers={"Host": f"held{index}.example.com"}
            )
            assert response.status == 421
        await settle()
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 6
        backend_window = held[2]
        mirrored = reporter.mirrored_summary()
        assert mirrored is not None
        assert mirrored[0] == 6
        assert mirrored[2] == backend_window

        # The report that could pay the window is processed at 3619, before
        # the window's hour runs at 3620, and only its response fails, at
        # 3621: the flush it triggered held the six lines unpaid.
        clock[0] = 3619
        fail_clock[0] = 3621
        response = await client.get("/", headers={"Host": "boundary.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if reporter._last_failure is not None:
                break
            await asyncio.sleep(0.01)
        assert reporter._last_failure is not None

        # The backend restarts, and the readiness that finds the fresh one
        # keeps the unacknowledged mirror for it, because no delivery
        # reached any backend past the window's hour.
        restarted = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
        monkeypatch.setattr(host_allowlist, "_refusals", restarted)
        reporter.ready_to_deliver()

        # The pending notice retries against the fresh backend, carrying
        # the unpaid mirror, which folds in and pays the one summary the
        # six lines owe, exactly once.
        delivered.clear()
        await settle()
        summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(summaries) == 1
        assert "suppressed 6 host-refusal log lines" in summaries[0]
        replays = [
            form
            for _at, form in delivered
            if form.get("host") == "boundary.example.com"
        ]
        assert replays
        assert int(replays[0]["mirrored"]) == 6
        assert replays[0]["mirrored_id"] == backend_window
        assert reporter.mirrored_summary() is None
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert console_summaries == []
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_failure_landing_before_the_payment_deadline_marks_no_mirror_paid(
    tmp_path, monkeypatch, root_log, caplog
):
    """A failure that lands before the window's hour has run says nothing
    about a payment: the report it belonged to reached the backend too
    early for the flush to pay the window, and the mirror is owed by
    whichever backend holds the window when that hour completes. The
    backend restarts, the readiness keeps the unacknowledged copy for the
    fresh one, and the pair summarizes the six lines once, by the fresh
    backend that folds them in."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)
    fail_clock = [None]

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append((clock[0], form))
        _body, _status, headers = deliver(form)
        if fail_clock[0] is not None:
            # The backend processed this report and the answer failed
            # before the window's hour had run.
            clock[0] = fail_clock[0]
            fail_clock[0] = None
            return web.Response(status=503)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend spends its hour's cap of lines while it answers, and
        # six more refusals are held back into its own window, which every
        # acknowledgement carries back: the console holds its mirror of it.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR):
            clock[0] = index
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        await settle()
        for index in range(6):
            clock[0] = 20 + index
            response = await client.get(
                "/", headers={"Host": f"held{index}.example.com"}
            )
            assert response.status == 421
        await settle()
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 6
        backend_window = held[2]

        # The report that could pay the window is processed at 3610 and its
        # response fails at 3615, both before the window's hour runs at
        # 3620: nothing paid the window, and nothing marks the copy paid.
        clock[0] = 3610
        fail_clock[0] = 3615
        response = await client.get("/", headers={"Host": "early.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if reporter._last_failure is not None:
                break
            await asyncio.sleep(0.01)
        assert reporter._last_failure is not None

        # The backend restarts, and the readiness keeps the mirror for the
        # fresh one. The window's hour completes at 3620, after the
        # failure, so the retry is let to land past it and the fresh
        # backend's flush pays the one summary the window owes.
        restarted = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
        monkeypatch.setattr(host_allowlist, "_refusals", restarted)
        reporter.ready_to_deliver()
        clock[0] = 3700
        delivered.clear()
        await settle()
        summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(summaries) == 1
        assert "suppressed 6 host-refusal log lines" in summaries[0]
        replays = [
            form for _at, form in delivered if form.get("host") == "early.example.com"
        ]
        assert replays
        assert int(replays[0]["mirrored"]) == 6
        assert replays[0]["mirrored_id"] == backend_window
        assert reporter.mirrored_summary() is None
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert console_summaries == []
    finally:
        await client.close()
        await answering_backend.close()


def _hour_host_headers(recorder, now):
    """The per-host pace of the lines the backend's hour has spent, in the
    two parallel lists the acknowledgement's envelope carries them on. The
    backend's own notice route answers from the same record this reads
    here; the regression carries the envelope until that construction
    lands on the backend's side of it."""
    spent = [
        (host, stamp)
        for host, stamp in recorder._last_lines.items()
        if now - stamp < supervisor.host_policy.HOUR_SECONDS
    ]
    if not spent:
        return {}
    hosts_header = getattr(
        supervisor, "ACCOUNTING_HOUR_HOSTS_HEADER", "X-Bazarr-Hour-Hosts"
    )
    host_lines_header = getattr(
        supervisor, "ACCOUNTING_HOUR_HOST_LINES_HEADER", "X-Bazarr-Hour-Host-Lines"
    )
    return {
        hosts_header: ",".join(host for host, _stamp in spent),
        host_lines_header: ",".join(str(stamp) for _host, stamp in spent),
    }


@pytest.mark.asyncio
async def test_an_outage_names_no_second_line_for_a_host_the_backend_already_logged(
    tmp_path, monkeypatch, root_log, caplog
):
    """While the backend answers, its own record writes the refusal lines,
    and the acknowledgement carries more than the hour's spent times back:
    it carries the hostname each line was logged for, so the pair's
    once-an-hour pace for a hostname survives the outage that follows. The
    console holds a repeat of an already logged hostname back and counts
    it into its own window, and the two layers together name the hostname
    once and pay the one summary the repeats owe. The line budget stays
    under its ceiling throughout, so the pace alone is what holds the
    repeat back."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        headers.update(_hour_host_headers(recorder, clock[0]))
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend answers, and the first refusal of a hostname is
        # reported, logged and acknowledged by it: one line, the pair's
        # one line for this hostname in this hour, written by the backend
        # while the console writes none of its own.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        clock[0] = 100
        response = await client.get("/", headers={"Host": "logged.example.com"})
        assert response.status == 421
        await settle()
        backend_lines = [
            message for message in root_log.messages if "refused a request" in message
        ]
        assert len(backend_lines) == 1
        assert [line for line in lines if line.startswith("Refused")] == []

        # The backend becomes unreachable, and the same hostname is refused
        # again within the hour it was logged in: the console is the only
        # layer that can be told, but the pair has already spent this
        # hostname's line, so the repeat is held back into the console's
        # own window and the hostname is named no second time.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        clock[0] = 200
        response = await client.get("/", headers={"Host": "logged.example.com"})
        assert response.status == 421
        named = [line for line in lines if line.startswith("Refused")]
        assert named == []

        # The held-back repeat is the window's one count, and the hour it
        # opened in pays it once.
        clock[0] = 3900
        response = await client.get("/", headers={"Host": "witness.example.com"})
        assert response.status == 421
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert len(console_summaries) == 1
        assert console_summaries[0].startswith("Suppressed 1 host-refusal lines")
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert backend_summaries == []
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_repeated_refusals_of_a_told_host_count_into_the_one_summary(
    tmp_path, monkeypatch, root_log, caplog
):
    """A hostname the backend was told about within the hour is skipped by
    its reports, so the repeats of it reach no recorder at the backend
    while it answers: the console counts every one of them into its own
    window, the same idempotent aggregate the outage's held-back lines
    count into, and the window pays the one summary the repeats owe. No
    layer summarizes them twice, and the pair's budget names the hostname
    once and counts the rest."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        headers.update(_hour_host_headers(recorder, clock[0]))
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend answers, and the first refusal of a hostname is
        # reported, acknowledged and logged by it.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        clock[0] = 0
        response = await client.get("/", headers={"Host": "often.example.com"})
        assert response.status == 421
        await settle()
        assert reporter.pending_reports() == []

        # The same hostname is refused twenty-nine more times while the
        # backend answers: no report goes out for a repeat, and no backend
        # counts it, so the console does, one suppressed line each.
        for index in range(29):
            clock[0] = 1 + index
            response = await client.get("/", headers={"Host": "often.example.com"})
            assert response.status == 421
        assert reporter.pending_reports() == []
        assert [line for line in lines if line.startswith("Refused")] == []

        # The repeats' hour runs, and the next refusal pays the one summary
        # the window owes, here at the console, the only recorder that ever
        # counted them.
        clock[0] = 3700
        response = await client.get("/", headers={"Host": "witness.example.com"})
        assert response.status == 421
        await settle()
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert len(console_summaries) == 1
        assert console_summaries[0].startswith("Suppressed 29 host-refusal lines")
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert backend_summaries == []
        backend_lines = [
            message for message in root_log.messages if "refused a request" in message
        ]
        assert len(backend_lines) == 2
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_repeat_past_the_pace_but_within_the_cooldown_gets_its_console_line(
    tmp_path, monkeypatch, root_log, caplog
):
    """A hostname's report cooldown outlives the pace of the line its
    backend logged: an acknowledgement at 104 holds the repeats back until
    3704, while the line logged at 100 lets the next one through at 3700. A
    repeat in between reaches no recorder at all, because no report goes
    out for a hostname the hour has already acknowledged, so the console is
    the pair's only one for it and the line its recorder grants is written:
    the refusal is named once, by whichever layer can write, and the
    hour's budget holds no slot that no layer ever named."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)
    holding = [False]
    release = asyncio.Event()

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        headers.update(_hour_host_headers(recorder, clock[0]))
        if holding[0]:
            # The backend processed the report and holds its answer while
            # the clock moves, so the line it logged lands at 100 and the
            # acknowledgement at 104.
            holding[0] = False
            await release.wait()
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        # The backend answers, and the first refusal of the hostname is
        # reported and logged by it: the backend writes the line at 100 and
        # holds the report's answer unresolved.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        clock[0] = 100
        holding[0] = True
        response = await client.get("/", headers={"Host": "boundary.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if delivered:
                break
            await asyncio.sleep(0.01)
        assert delivered
        backend_lines = [
            message for message in root_log.messages if "refused a request" in message
        ]
        assert len(backend_lines) == 1
        assert [line for line in lines if line.startswith("Refused")] == []

        # The answer lands at 104, so the acknowledgement's cooldown holds
        # the hostname back until 3704, while the pace of the line logged at
        # 100 expires at 3700.
        clock[0] = 104
        release.set()
        for _ in range(2000):
            if not reporter.pending_reports():
                break
            await asyncio.sleep(0.01)
        assert reporter.pending_reports() == []
        assert [line for line in lines if line.startswith("Refused")] == []

        # The repeat in between reaches no recorder: no report goes out for
        # a hostname the hour has already acknowledged, so the console is
        # the pair's only one for it, and the line its recorder grants is
        # written.
        clock[0] = 3701
        response = await client.get("/", headers={"Host": "boundary.example.com"})
        assert response.status == 421
        named = [line for line in lines if line.startswith("Refused")]
        assert len(named) == 1
        assert "boundary.example.com" in named[0]
        assert reporter.pending_reports() == []
        assert reporter._lines.hour_suppressed_window() is None

        # The pair named the hostname once in each hour its pace governs,
        # the backend at 100 and the console at 3701, and neither layer
        # wrote a second line for it or counted one it held back.
        backend_lines = [
            message for message in root_log.messages if "refused a request" in message
        ]
        assert len(backend_lines) == 1
        assert [line for line in lines if line.startswith("Suppressed")] == []
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_the_backends_acknowledgement_carries_the_pace_of_each_host_it_logged(
    tmp_path, monkeypatch, root_log, caplog
):
    """A backend that logs a hostname answers the report that told it with
    more than the hour's spent line times: the route's own acknowledgement
    carries each hostname the hour has spent a line for, with the time of
    its line, in the two parallel lists the console folds as a pace. The
    answer draws both from the same record, so a console that folds it
    holds every hostname the backend named from being named again in the
    same hour, whichever layer ends up the only one that can write."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    acknowledged = []

    async def notice(request):
        form = dict(await request.post())
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        acknowledged.append(dict(headers))
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend answers, and the first refusal of each of two
        # hostnames is reported and logged by it: one line each, the
        # hour's own lines, written by the backend while the console
        # writes none of its own.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        clock[0] = 100
        response = await client.get("/", headers={"Host": "first.example.com"})
        assert response.status == 421
        await settle()
        clock[0] = 200
        response = await client.get("/", headers={"Host": "second.example.com"})
        assert response.status == 421
        await settle()
        backend_lines = [
            message for message in root_log.messages if "refused a request" in message
        ]
        assert len(backend_lines) == 2
        assert [line for line in lines if line.startswith("Refused")] == []

        # The acknowledgement of the second report answers with the pace
        # of both lines the hour has spent: the hostnames they were logged
        # for, in the order the record holds them, each with the time of
        # its own line, on the two parallel headers the console folds, and
        # the times are the hour's own, the same ones the aggregate
        # answer carries.
        answer = acknowledged[-1]
        assert supervisor.ACCOUNTING_HOUR_HOSTS_HEADER in answer
        assert answer[supervisor.ACCOUNTING_HOUR_HOSTS_HEADER] == (
            "first.example.com,second.example.com"
        )
        assert (
            answer[supervisor.ACCOUNTING_HOUR_HOST_LINES_HEADER]
            == answer[host_allowlist.HOUR_LINES_HEADER]
        )
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_an_outage_names_no_second_line_from_the_pace_the_route_s_answer_carried(
    tmp_path, monkeypatch, root_log, caplog
):
    """The console consequence of the route's own answer, with no envelope
    the test builds for it: a backend that logs a hostname acknowledges the
    report that told it, and the console folds nothing but the answer. Once
    the backend becomes unreachable, the same hostname refused again within
    the hour is held back into the console's own window, because the pace
    the answer carried has already spent this hour's line for it, and the
    pair names the hostname once and pays the one summary the repeats
    owe."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend answers, and the first refusal of a hostname is
        # reported, logged and acknowledged by it: one line, the pair's
        # one line for this hostname in this hour, and the answer itself
        # carries the hostname's pace back to the console that folds it.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        clock[0] = 100
        response = await client.get("/", headers={"Host": "logged.example.com"})
        assert response.status == 421
        await settle()
        backend_lines = [
            message for message in root_log.messages if "refused a request" in message
        ]
        assert len(backend_lines) == 1
        assert [line for line in lines if line.startswith("Refused")] == []

        # The backend becomes unreachable, and the same hostname is refused
        # again within the hour it was logged in: the console is the only
        # layer that can be told, but the pace the answer carried has
        # already spent this hostname's line, so the repeat is held back
        # into the console's own window and the hostname is named no
        # second time.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        clock[0] = 200
        response = await client.get("/", headers={"Host": "logged.example.com"})
        assert response.status == 421
        named = [line for line in lines if line.startswith("Refused")]
        assert named == []

        # The held-back repeat is the window's one count, and the hour it
        # opened in pays it once.
        clock[0] = 3900
        response = await client.get("/", headers={"Host": "witness.example.com"})
        assert response.status == 421
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert len(console_summaries) == 1
        assert console_summaries[0].startswith("Suppressed 1 host-refusal lines")
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert backend_summaries == []
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_carry_restored_after_a_readiness_swap_is_dropped_not_recarried(
    tmp_path, monkeypatch, root_log, caplog
):
    """The report that first reaches an answering backend carries this
    console's suppressed window, and the backend folds it into its own
    before it builds the answer. A delivery whose answer is still unresolved
    when readiness swears in a fresh backend belongs to the one its request
    went to: the fresh generation holds no record of the fold, so a copy
    restored after the swap would be carried to a backend that counts the
    lines a second time. The stale carry is dropped instead, exactly the
    way a mirror whose payment the old backend made is, and the pair keeps
    the one summary whichever backend logged it."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)
    holding = [False]
    release = asyncio.Event()

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append((clock[0], form))
        _body, _status, headers = deliver(form)
        if holding[0]:
            # The answer this delivery waits on stays unresolved while the
            # backend it reached is swapped for a fresh one.
            holding[0] = False
            await release.wait()
            return web.Response(status=503)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend cannot be told, so this console names the hour's cap of
        # lines itself and holds six more refusals back into its own window.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR):
            clock[0] = index
            response = await client.get(
                "/", headers={"Host": f"down{index}.example.com"}
            )
            assert response.status == 421
        for index in range(6):
            clock[0] = 20 + index
            response = await client.get(
                "/", headers={"Host": f"held{index}.example.com"}
            )
            assert response.status == 421
        held = reporter._lines.hour_suppressed_window()
        assert held is not None
        assert held[0] == 6
        window_id = held[2]

        # The backend answers again, and the first report reaches it carrying
        # the console's window, which the backend folds into its own before
        # the answer is built. The answer is held unresolved.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        reporter.ready_to_deliver()
        clock[0] = 100
        holding[0] = True
        response = await client.get("/", headers={"Host": "carrier.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if delivered:
                break
            await asyncio.sleep(0.01)
        assert delivered
        assert "suppressed" in delivered[0][1]
        assert int(delivered[0][1]["suppressed"]) == 6
        assert delivered[0][1]["suppressed_id"] == window_id

        # The window's hour runs while the answer is unresolved, and the
        # backend that folded the window pays the one summary it owes, the
        # way any notice arrival or health visit would.
        clock[0] = 3625
        host_allowlist._flush_suppressed_summary()
        summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(summaries) == 1

        # The backend restarts, and the readiness swears the fresh one in
        # while the delivery's answer is still unresolved, so the carry
        # belongs to a generation that is gone.
        restarted = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
        monkeypatch.setattr(host_allowlist, "_refusals", restarted)
        reporter.ready_to_deliver()
        delivered.clear()

        # The held answer fails. The delivery reached the old backend, so
        # the stale carry is dropped rather than restored: the fresh
        # backend never hears of the six lines.
        release.set()
        await settle()
        replays = [
            form
            for _at, form in delivered
            if "suppressed" in form or "suppressed_id" in form
        ]
        assert replays == []

        # The six refusals are summarized once, by the line the old backend
        # paid, and nowhere again: the fresh backend folds nothing in and
        # this console emits nothing of its own.
        summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(summaries) == 1
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert console_summaries == []
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_an_unpaid_carry_survives_a_readiness_swap_that_never_processed_it(
    tmp_path, monkeypatch, root_log, caplog
):
    """The report that first reaches an answering backend carries this
    console's suppressed window, and the answer can fail before the backend
    processed anything: no arrival, no fold, no payment, whatever the
    delivery's reach says. Readiness swears the fresh backend in while that
    answer is still unresolved, and the delayed failure lands in the
    generation that is gone: the record of completed windows the two
    processes share names no payment for the window, so the unpaid copy
    keeps its place in the slot and the next report carries it to the fresh
    backend, which folds the lines in and pays the one summary they owe. A
    generation that never processed the window loses no accounting of it."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)
    holding = [False]
    release = asyncio.Event()

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append((clock[0], form))
        if holding[0]:
            # The answer fails before the backend processed anything, and
            # it stays unresolved while the backend it reached is swapped
            # for a fresh one.
            holding[0] = False
            await release.wait()
            return web.Response(status=503)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend cannot be told, so this console names the hour's cap of
        # lines for one hostname and holds the twenty-one further refusals of
        # it back into its own window.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR + 1):
            clock[0] = index
            response = await client.get("/", headers={"Host": "repeat.example.com"})
            assert response.status == 421
        held = reporter._lines.hour_suppressed_window()
        assert held is not None
        assert held[0] == supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR
        window_id = held[2]

        # The backend answers again, and the first report reaches it carrying
        # the console's window. The backend never processes the report: its
        # answer is held unresolved and fails before anything did.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        reporter.ready_to_deliver()
        clock[0] = 100
        holding[0] = True
        response = await client.get("/", headers={"Host": "carrier.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if delivered:
                break
            await asyncio.sleep(0.01)
        assert delivered
        assert "suppressed" in delivered[0][1]
        assert int(delivered[0][1]["suppressed"]) == (
            supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR
        )
        assert delivered[0][1]["suppressed_id"] == window_id

        # The backend restarts, and the readiness swears the fresh one in
        # while the delivery's answer is still unresolved, so the answer
        # that lands belongs to a generation that is gone.
        restarted = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
        monkeypatch.setattr(host_allowlist, "_refusals", restarted)
        reporter.ready_to_deliver()
        delivered.clear()

        # The held answer fails. The shared record names no payment for the
        # window, because the backend the request reached processed nothing:
        # the unpaid copy keeps its place, and the next report carries it to
        # the fresh backend, which folds the held-back lines in.
        release.set()
        await settle()
        replays = [
            form
            for _at, form in delivered
            if "suppressed" in form or "suppressed_id" in form
        ]
        assert replays
        assert int(replays[0]["suppressed"]) == (
            supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR
        )
        assert replays[0]["suppressed_id"] == window_id

        # The fresh backend folded the unpaid window in, and the flush that
        # follows any arrival pays the one summary the held-back lines owe:
        # the restart lost no accounting of them, and neither layer counts
        # them a second time.
        clock[0] = 3700
        host_allowlist._flush_suppressed_summary()
        summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(summaries) == 1
        assert (
            f"suppressed {supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR} "
            "host-refusal log lines"
        ) in summaries[0]
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert console_summaries == []
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_an_unpaid_carry_keeps_its_place_past_the_retention_span(
    tmp_path, monkeypatch, root_log, caplog
):
    """The report that first reaches an answering backend carries this
    console's suppressed window, and the answer can fail before the
    backend processed anything: no arrival, no fold, no payment. The
    backend then stays unreachable past the whole span the pair keeps
    for a sent copy no answer resolved, and the record of completed
    windows still names no payment for the window, because no layer ever
    logged one: the unpaid copy keeps its place in the slot past that
    span as well, so the report that next carries it meets a backend
    that never counted its ID, folds it in once and pays the one summary
    the held-back lines owe. The span bounds only a copy whose payment
    the record can prove, because a paid copy is the one a backend that
    forgot it would count a second time."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)
    failing = [False]

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        if failing[0]:
            # The answer fails before the backend processed anything: no
            # receipt, no fold, no payment.
            failing[0] = False
            return web.Response(status=503)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend cannot be told, so this console names one line for the
        # hostname and holds the twenty further refusals of it back into its
        # own window.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR + 1):
            clock[0] = index
            response = await client.get("/", headers={"Host": "repeat.example.com"})
            assert response.status == 421
        held = reporter._lines.hour_suppressed_window()
        assert held is not None
        assert held[0] == supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR
        window_id = held[2]

        # The backend answers again, and the first report of the
        # still-pending notice reaches it carrying the console's window. The
        # backend never processes the report: its answer fails before
        # anything did, and the console stamps the failure of the exchange
        # with no receipt to reconcile it, so the copy waits in the slot,
        # sent and unresolved.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        reporter.ready_to_deliver()
        clock[0] = 100
        failing[0] = True
        response = await client.get("/", headers={"Host": "carrier.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if delivered and reporter._last_failure is not None:
                break
            await asyncio.sleep(0.01)
        assert "suppressed" in delivered[0]
        assert int(delivered[0]["suppressed"]) == (
            supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR
        )
        assert delivered[0]["suppressed_id"] == window_id

        # The backend becomes unreachable, and the silence outlasts the whole
        # span the pair keeps for a sent copy no answer resolved, with the
        # shared record naming no payment for the window, because the
        # backend that took the delivery in processed nothing and wrote
        # nothing.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        clock[0] = 100 + int(supervisor.host_policy.CARRY_RETENTION_SECONDS) + 60

        # The backend recovers past that span, one that never counted the
        # window's ID: the unpaid copy keeps its place, and the retry of the
        # still-pending notice carries it, so the backend folds the
        # held-back lines in and pays the one summary they owe.
        restarted = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
        monkeypatch.setattr(host_allowlist, "_refusals", restarted)
        reporter.ready_to_deliver()
        delivered.clear()
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for _ in range(2000):
            if delivered:
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        replays = [form for form in delivered if "suppressed" in form]
        assert replays
        assert int(replays[0]["suppressed"]) == (
            supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR
        )
        assert replays[0]["suppressed_id"] == window_id
        await settle()
        assert reporter.pending_reports() == []

        # The recovery folded the unpaid window in, and the flush that
        # follows any arrival pays the one summary the held-back lines owe:
        # the pair loses no accounting of them to the span, and neither
        # layer counts them a second time.
        summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(summaries) == 1
        assert (
            f"suppressed {supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR} "
            "host-refusal log lines"
        ) in summaries[0]
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert console_summaries == []
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_payment_processed_past_the_deadline_is_proved_by_the_shared_record(
    tmp_path, monkeypatch, root_log, caplog
):
    """The backend pays a due window at the arrival, and the moment the
    request went out is not the arrival: a report sent before the window's
    hour had run can be processed after it, and its answer can be lost, so
    the send time says nothing about the payment. The payment is written to
    the record the two processes share before the answer is built, so the
    readiness that finds a fresh backend after the restart reads it there,
    drops the paid copy, and the six lines are summarized once, by the
    backend that paid them."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)
    slow_clock = [None]

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append((clock[0], form))
        if slow_clock[0] is not None:
            # The backend processes this report past the deadline its send
            # time fell short of, and only its answer is lost.
            clock[0] = slow_clock[0]
            slow_clock[0] = None
            _body, _status, headers = deliver(form)
            return web.Response(status=503)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend spends its hour's cap of lines while it answers, and
        # six more refusals are held back into its own window, which every
        # acknowledgement carries back: the console holds its mirror of it.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR):
            clock[0] = index
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        await settle()
        for index in range(6):
            clock[0] = 20 + index
            response = await client.get(
                "/", headers={"Host": f"held{index}.example.com"}
            )
            assert response.status == 421
        await settle()
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 6
        backend_window = held[2]
        mirrored = reporter.mirrored_summary()
        assert mirrored is not None
        assert mirrored[0] == 6
        assert mirrored[2] == backend_window

        # The report that could pay the window went out at 3619, before the
        # window's hour runs at 3620, and the backend processed it at 3621,
        # past the hour: the flush paid the one summary the window owes, and
        # only the answer was lost.
        clock[0] = 3619
        slow_clock[0] = 3621
        response = await client.get("/", headers={"Host": "boundary.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if reporter._last_failure is not None:
                break
            await asyncio.sleep(0.01)
        assert reporter._last_failure is not None
        summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(summaries) == 1
        assert "suppressed 6 host-refusal log lines" in summaries[0]

        # The backend restarts, and the readiness that finds the fresh one
        # reads the shared record: the payment is there, so the paid copy is
        # dropped and the fresh backend never hears of the six lines.
        restarted = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
        monkeypatch.setattr(host_allowlist, "_refusals", restarted)
        reporter.ready_to_deliver()
        delivered.clear()
        await settle()
        replays = [
            form
            for _at, form in delivered
            if form.get("host") == "boundary.example.com"
        ]
        assert replays
        assert "mirrored" not in replays[0]
        assert "mirrored_id" not in replays[0]
        assert reporter.mirrored_summary() is None

        # The six refusals are summarized once, by the line the lost backend
        # paid, and nowhere again.
        summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(summaries) == 1
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert console_summaries == []
    finally:
        await client.close()
        await answering_backend.close()


def test_payments_the_two_layers_make_together_keep_both_proofs_for_a_restart(
    tmp_path, monkeypatch
):
    """The record of completed windows is the pair's one shared proof of
    payment, and both processes write it: the backend pays a window at the
    arrival of a report and the console pays its own on the worker's timer,
    so two payments can be in flight at once. Each update reads the record,
    merges its payment in and replaces the file, so the updates are
    serialized against each other and a restart that reads the record
    afterwards finds every payment the pair made: neither layer's proof can
    be erased by the other's write."""
    from app import host_policy

    record = str(tmp_path / "config" / "host-refusal-completed-windows.json")

    # The two updates are driven the way the pair's real ones interleave:
    # the first reads the record and holds before it writes, the second
    # reads while the first holds, and both writes land. Without the
    # serialization the second read names none of the first payment, and
    # whichever replace lands last erases the other layer's proof.
    real_read = host_policy._read_completed_windows_record
    reads = []
    first_read = threading.Event()
    second_read = threading.Event()
    first_writes = threading.Event()

    def reading(path):
        result = real_read(path)
        reads.append(path)
        if len(reads) == 1:
            first_read.set()
            assert first_writes.wait(timeout=10)
        else:
            second_read.set()
        return result

    monkeypatch.setattr(host_policy, "_read_completed_windows_record", reading)

    def pay(window_id):
        host_policy.record_completed_windows([window_id], 3700, path=record)

    first = threading.Thread(target=pay, args=("first-window",))
    first.start()
    assert first_read.wait(timeout=10)
    second = threading.Thread(target=pay, args=("second-window",))
    second.start()
    # The second update reads the record only once the first has finished:
    # a read that arrives while the first still holds is the unlocked race
    # itself, so it is watched for and not waited on.
    second_read.wait(timeout=0.5)
    first_writes.set()
    first.join(timeout=10)
    second.join(timeout=10)
    assert not first.is_alive()
    assert not second.is_alive()

    # The restart reads the record cold, the way a process that lost every
    # in-memory completion does, and both proofs are there.
    monkeypatch.undo()
    assert host_policy.completed_windows_record_has("first-window", record)
    assert host_policy.completed_windows_record_has("second-window", record)


def test_a_notices_outcome_survives_the_receipt_written_beside_it(
    tmp_path, monkeypatch
):
    """The record of notices is the pair's reconciliation of one delivery,
    and its two facts can be in flight at once: the backend writes the
    receipt of a retry before it processes it, beside the outcome of the
    arrival before it, and each update reads the record, merges its fact
    in and replaces the file. The whole read-merge-replace is held against
    the next on the lock file beside the record, so a receipt that reads
    while an outcome holds cannot replace the file without the outcome in
    it: the console that reads the record back after both finds the
    outcome beside the receipt, and the failure of the same notice names
    no refusal a second time. Without the hold the receipt's replace lands
    last on a read that named no outcome, and the console would name the
    refusal again beside the line the backend already spent on it."""
    from app import host_policy

    record = str(tmp_path / "config" / "host-refusal-notice-receipts.json")

    # The two updates are driven the way the pair's real ones interleave:
    # the retry's receipt reads the record first and holds between its
    # read and its write, the outcome of the arrival before it reads while
    # the receipt holds and writes its proof, and only then does the held
    # receipt replace the file. Without the serialization the receipt's
    # read names none of the outcome, and its replace, landing last,
    # erases the proof the console's failure path reads.
    real_read = host_policy._read_notice_receipts_record
    receipt_read = threading.Event()
    outcome_read = threading.Event()
    receipt_written = threading.Event()

    def reading(path):
        result = real_read(path)
        if not receipt_read.is_set():
            receipt_read.set()
            assert receipt_written.wait(timeout=10)
            return result
        outcome_read.set()
        return result

    monkeypatch.setattr(host_policy, "_read_notice_receipts_record", reading)

    def write_receipt():
        host_policy.record_notice_receipt("the-notice", 7301, path=record)

    def write_outcome():
        host_policy.record_notice_accounted("the-notice", 100, path=record)

    receipt = threading.Thread(target=write_receipt)
    receipt.start()
    assert receipt_read.wait(timeout=10)
    outcome = threading.Thread(target=write_outcome)
    outcome.start()
    # The outcome's read is watched for and not waited on: a read that
    # arrives while the receipt still holds is the unlocked race itself,
    # so it is joined only when it happened.
    if outcome_read.wait(timeout=0.5):
        outcome.join(timeout=10)
    receipt_written.set()
    receipt.join(timeout=10)
    outcome.join(timeout=10)
    assert not receipt.is_alive()
    assert not outcome.is_alive()

    # The console reads the record back cold, the way its failure path
    # does, and both facts of the one notice are there.
    monkeypatch.undo()
    assert host_policy.notice_receipt_has("the-notice", record)
    assert host_policy.notice_accounted_has("the-notice", record)


@pytest.mark.asyncio
async def test_a_refusal_failing_before_processing_keeps_the_unpaid_mirror(
    tmp_path, monkeypatch, root_log, caplog
):
    """A failure that lands before the backend processed the report paid
    nothing, whatever the send time said: the flush that pays a window runs
    at the arrival, and an answer that failed without one arrived nowhere.
    The readiness that finds a fresh backend reads the shared record, names
    no payment for the window, and keeps the unacknowledged copy for the
    fresh one, which folds it in and pays the one summary the six lines
    owe."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)
    unprocessed = [False]

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append((clock[0], form))
        if unprocessed[0]:
            # The answer fails before the backend processed anything: no
            # arrival, no flush, no payment.
            unprocessed[0] = False
            return web.Response(status=503)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend spends its hour's cap of lines while it answers, and
        # six more refusals are held back into its own window, which every
        # acknowledgement carries back: the console holds its mirror of it.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR):
            clock[0] = index
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        await settle()
        for index in range(6):
            clock[0] = 20 + index
            response = await client.get(
                "/", headers={"Host": f"held{index}.example.com"}
            )
            assert response.status == 421
        await settle()
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 6
        backend_window = held[2]
        mirrored = reporter.mirrored_summary()
        assert mirrored is not None
        assert mirrored[0] == 6
        assert mirrored[2] == backend_window

        # The report went out past the window's hour at 3625, and the answer
        # failed before the backend processed anything: no flush paid the
        # window, and no send time can claim it did.
        clock[0] = 3625
        unprocessed[0] = True
        response = await client.get("/", headers={"Host": "payer.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if any(
                line.startswith("Refused") and "payer.example.com" in line
                for line in lines
            ):
                break
            await asyncio.sleep(0.01)
        assert any(
            line.startswith("Refused") and "payer.example.com" in line for line in lines
        )

        # The backend restarts, and the readiness that finds the fresh one
        # reads the shared record: no payment is named for the window, so
        # the unpaid copy keeps its place for the fresh backend.
        restarted = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
        monkeypatch.setattr(host_allowlist, "_refusals", restarted)
        reporter.ready_to_deliver()
        delivered.clear()
        await settle()
        replays = [
            form for _at, form in delivered if form.get("host") == "payer.example.com"
        ]
        assert replays
        assert int(replays[0]["mirrored"]) == 6
        assert replays[0]["mirrored_id"] == backend_window
        assert reporter.mirrored_summary() is None

        # The fresh backend folded the unpaid window in and paid the one
        # summary the six lines owe, exactly once, and this console emitted
        # nothing of its own.
        summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(summaries) == 1
        assert "suppressed 6 host-refusal log lines" in summaries[0]
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert console_summaries == []
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_acknowledged_repeats_flush_their_summary_when_the_traffic_stops(
    tmp_path, monkeypatch, root_log, caplog
):
    """A hostname the backend was told about within the hour is skipped by
    its reports, so the console counts every repeat of it into its own
    window, and the pair owes the repeats one summary. The summary falls
    due after the last refusal, when no request is arriving to pay it and
    no report is going out, so the delivery worker's own bounded timer is
    what pays it: the summary of a stream of refusals that stopped is not
    taken with it by the stopping."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend answers, and the first refusal of a hostname is
        # reported, acknowledged and logged by it.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        clock[0] = 0
        response = await client.get("/", headers={"Host": "often.example.com"})
        assert response.status == 421
        await settle()

        # The same hostname is refused twenty-nine more times while the
        # backend answers: no report goes out for a repeat, so the console
        # counts each one into its own window.
        for index in range(29):
            clock[0] = 1 + index
            response = await client.get("/", headers={"Host": "often.example.com"})
            assert response.status == 421
        assert reporter.pending_reports() == []
        assert [line for line in lines if line.startswith("Refused")] == []

        # The repeats' hour runs and the traffic stops: no request arrives
        # and no report goes out, so the worker's own timer is what pays
        # the one summary the twenty-nine repeats owe.
        clock[0] = 3700
        for _ in range(200):
            if any(line.startswith("Suppressed") for line in lines):
                break
            await asyncio.sleep(0.01)
        summaries = [line for line in lines if line.startswith("Suppressed")]
        assert len(summaries) == 1
        assert summaries[0].startswith("Suppressed 29 host-refusal lines")
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert backend_summaries == []
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_the_consoles_due_window_and_its_overlapping_mirror_pay_the_one_summary(
    tmp_path, monkeypatch, root_log, caplog
):
    """The backend holds a window of its own, the one line its hour's cap
    held back, and the acknowledgement carries it back, so the console
    mirrors it. A repeat of a hostname the backend acknowledged is then
    skipped by its reports, so no report is due to carry either window
    anywhere, and the console counts it into a window of its own, one
    that overlaps the mirrored hour. Once both hours have run and the
    traffic has stopped, the console pays the two as the one summary the
    hour's budget rules name, the counts added under the one owner that
    holds both, and the payment completes the mirrored window on the
    record the pair shares, so the backend's own payment reads the proof
    and drops the copy it holds instead of logging a second line beside
    the one."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend answers while the console refuses: the reported
        # hostnames spend the backend's hour's cap of lines, one line each,
        # and the one past the cap is held back into a window of the
        # backend's own, which the acknowledgement of its report carries
        # back to the console.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR + 1):
            clock[0] = index
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        await settle()
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 1
        mirrored = reporter.mirrored_summary()
        assert mirrored is not None
        assert mirrored[0] == 1
        assert mirrored[2] == held[2]

        # A repeat of a hostname the backend acknowledged is skipped by its
        # reports, so no report is due: the console counts it into a window
        # of its own, one that overlaps the mirrored hour, and the two
        # windows owe the pair one summary between them.
        clock[0] = 25
        response = await client.get("/", headers={"Host": "up0.example.com"})
        assert response.status == 421
        own = reporter._lines.hour_suppressed_window()
        assert own is not None
        assert own[0] == 1
        assert own[2] != held[2]
        assert reporter.pending_reports() == []

        # Both windows' hours run and the traffic stops, with no report due
        # to carry either anywhere: the worker's own timer pays, and the
        # console pays the two windows as the one summary they owe, opened
        # at whichever window opened first, and holds no mirror after.
        clock[0] = 3700
        for _ in range(200):
            if any(line.startswith("Suppressed") for line in lines):
                break
            await asyncio.sleep(0.01)
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert len(console_summaries) == 1
        assert console_summaries[0].startswith(
            "Suppressed 2 host-refusal lines between "
        )
        assert reporter.mirrored_summary() is None

        # A refusal that follows lands at the backend and pays nothing there:
        # the console's payment completed the mirrored window on the record
        # the pair shares, so the backend's own flush reads the proof and
        # drops the copy it holds instead of logging a second line.
        clock[0] = 3701
        response = await client.get("/", headers={"Host": "witness.example.com"})
        assert response.status == 421
        for _ in range(6000):
            if not reporter.pending_reports():
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert reporter.pending_reports() == []

        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(console_summaries) == 1
        assert console_summaries[0].startswith(
            "Suppressed 2 host-refusal lines between "
        )
        assert backend_summaries == []
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_console_window_overlapping_a_mirrored_one_claims_the_one_summary_before_either_pays(
    tmp_path, monkeypatch, root_log, caplog
):
    """The console can hold two overlapping windows, the one an
    acknowledgement mirrored back and one of its own that a repeat
    counted, and the pair owes their counts one summary, one line, under
    the hour's budget rules: the console that holds both is the one that
    pays them, so it takes the claim on the mirror's identity the moment
    it holds the two, before either hour runs. The backend's own timer
    then reaches the mirrored window first and meets the claim: it drops
    the copy it holds and logs nothing, and the console's own window
    coming due pays the two windows' counts as the one summary they owe,
    the counts added, opened at whichever window opened first. A refusal
    that follows is told to the backend and carries the console no window
    at all, and the mirror holds nothing after."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend spends its hour's cap of lines while it answers, the
        # one past the cap is held back into a window of the backend's own,
        # and the acknowledgement carries that window back: the console
        # mirrors it.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR + 1):
            clock[0] = index
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        await settle()
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 1
        mirrored = reporter.mirrored_summary()
        assert mirrored is not None
        assert mirrored[2] == held[2]

        # A repeat of a hostname the backend acknowledged is skipped by its
        # reports, so the console counts it into a window of its own, one
        # that overlaps the mirrored hour.
        clock[0] = 25
        response = await client.get("/", headers={"Host": "up0.example.com"})
        assert response.status == 421
        own = reporter._lines.hour_suppressed_window()
        assert own is not None
        assert own[0] == 1
        assert own[2] != held[2]

        # The console holds both windows now, its own and the mirrored
        # one, and the one summary the pair owes them is this console's to
        # pay: the claim on the mirror's identity is taken before either
        # hour runs, so whichever moment the backend's own timer flushes,
        # it meets the proof and drops the copy it holds.
        for _ in range(200):
            if supervisor.host_policy.completed_windows_record_has(held[2]):
                break
            await asyncio.sleep(0.01)
        assert supervisor.host_policy.completed_windows_record_has(held[2])
        assert reporter.mirrored_summary() is not None

        # The mirrored window's hour runs first, and the backend's own
        # timer flushes with no request anywhere: it meets the claim the
        # console took, drops the copy it holds and logs nothing, and the
        # one summary the two windows owe stays with the layer that holds
        # both.
        clock[0] = 3621
        host_allowlist.stop_summary_flushes()
        host_allowlist.start_summary_flushes()
        for _ in range(600):
            if recorder.hour_suppressed_window() is None:
                break
            await asyncio.sleep(0.01)
        assert recorder.hour_suppressed_window() is None
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert backend_summaries == []

        # The console's own window comes due after it, and a refusal
        # arrives: the console pays the two windows' counts as the one
        # summary it claimed, the mirror's and its own, and drops the copy
        # it held with the payment it stands for. The report the refusal
        # queues carries the console no window at all.
        clock[0] = 3626
        response = await client.get("/", headers={"Host": "later.example.com"})
        assert response.status == 421
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert len(console_summaries) == 1
        assert console_summaries[0].startswith(
            "Suppressed 2 host-refusal lines between "
        )
        assert reporter.mirrored_summary() is None
        assert reporter._lines.hour_suppressed_window() is None
        await settle()
        assert reporter.pending_reports() == []
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert backend_summaries == []
        assert supervisor.host_policy.completed_windows_record_has(held[2])
        assert supervisor.host_policy.completed_windows_record_has(own[2])
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_the_console_worker_pays_the_one_summary_the_console_claimed_before_the_backends_timer(
    tmp_path, monkeypatch, root_log, caplog
):
    """The pair can hold two overlapping windows with both timers running,
    the backend's paced flush and the console's delivery worker, and no
    request arriving anywhere: the console took the claim on the mirror's
    identity when it came to hold both windows, before either hour ran,
    so the backend's timer reaches the mirrored window first, meets the
    claim, drops the copy it holds and logs nothing. The console's worker
    then looks on its paced wait and pays the two windows' counts as the
    one summary they owe, the counts added under the claim it took, and
    holds no mirror and no window after: the pair keeps the one line its
    two windows owe the hour, counting each refusal exactly once."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend spends its hour's cap while it answers, the one past
        # the cap is held back into the backend's own window, and the
        # acknowledgement mirrors it back to the console.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR + 1):
            clock[0] = index
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        await settle()
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 1
        mirrored = reporter.mirrored_summary()
        assert mirrored is not None
        assert mirrored[2] == held[2]

        # A repeat of a hostname the backend acknowledged opens the
        # console's own overlapping window, with no report due to carry
        # either window anywhere.
        clock[0] = 25
        response = await client.get("/", headers={"Host": "up0.example.com"})
        assert response.status == 421
        own = reporter._lines.hour_suppressed_window()
        assert own is not None
        assert own[0] == 1
        assert own[2] != held[2]
        assert reporter.pending_reports() == []

        # The console holds both windows now, its own and the mirrored
        # one, and the one summary the pair owes them is this console's to
        # pay: the claim on the mirror's identity is taken before either
        # hour runs, so whichever timer reaches the mirror, it meets the
        # proof and drops the copy it holds.
        for _ in range(200):
            if supervisor.host_policy.completed_windows_record_has(held[2]):
                break
            await asyncio.sleep(0.01)
        assert supervisor.host_policy.completed_windows_record_has(held[2])

        # Both windows' hours have run, both timers are armed, and no
        # request arrives: the backend's paced flush reaches the mirrored
        # window first and meets the claim the console took, so it drops
        # the copy it holds and logs nothing, and the one summary the two
        # windows owe stays with the layer that holds both.
        clock[0] = 3621
        host_allowlist.stop_summary_flushes()
        host_allowlist.start_summary_flushes()
        for _ in range(600):
            if recorder.hour_suppressed_window() is None:
                break
            await asyncio.sleep(0.01)
        assert recorder.hour_suppressed_window() is None
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert backend_summaries == []

        # The console's worker looks on the paced wait that follows and
        # pays the two windows as the one summary they owe, the counts of
        # both under the claim it took, and holds no mirror and no window
        # after.
        clock[0] = 3626
        await asyncio.sleep(0.3)
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert len(console_summaries) == 1
        assert console_summaries[0].startswith(
            "Suppressed 2 host-refusal lines between "
        )
        assert reporter.mirrored_summary() is None
        assert reporter._lines.hour_suppressed_window() is None
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert backend_summaries == []
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_whichever_timer_reaches_the_mirror_first_the_claim_keeps_the_one_summary_whole(
    tmp_path, monkeypatch, root_log, caplog
):
    """Both timers can be one step from paying the same window, the
    backend's paced flush and the console's aggregate holding the mirrored
    copy, and neither has read the other's proof yet. The console took the
    claim on the mirror's identity when it came to hold both windows,
    before either hour ran, so the payment decision is already this
    console's whichever timer reaches the mirror first: the backend's
    flush meets the claim, drops the copy it holds and logs nothing, and
    the console pays the two windows' counts as the one summary they owe,
    the counts added, however closely the two payments overlap and
    however late the loser runs."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend spends its hour's cap while it answers, the one past
        # the cap is held back into a window of the backend's own, and the
        # acknowledgement carries that window back: the console mirrors it.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR + 1):
            clock[0] = index
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        await settle()
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 1
        mirrored = reporter.mirrored_summary()
        assert mirrored is not None
        assert mirrored[2] == held[2]

        # A repeat of a hostname the backend acknowledged opens the
        # console's own overlapping window, with no report due to carry
        # either window anywhere.
        clock[0] = 25
        response = await client.get("/", headers={"Host": "up0.example.com"})
        assert response.status == 421
        own = reporter._lines.hour_suppressed_window()
        assert own is not None
        assert own[0] == 1
        assert own[2] != held[2]

        # The console holds both windows now, its own and the mirrored
        # one, and the one summary the pair owes them is this console's to
        # pay: the claim on the mirror's identity is taken before either
        # hour runs, so whichever timer reaches the mirror, it meets the
        # proof and drops the copy it holds.
        for _ in range(200):
            if supervisor.host_policy.completed_windows_record_has(held[2]):
                break
            await asyncio.sleep(0.01)
        assert supervisor.host_policy.completed_windows_record_has(held[2])

        # Both windows' hours have run, and the backend's flush is
        # interleaved inside the console's own payment, between the
        # console's read of the mirror and its combining of the two
        # windows, so the two payments overlap the way two timers can:
        # the backend meets the claim the console took, drops the copy it
        # holds and logs nothing, and the console pays the two windows'
        # counts as the one summary they owe, whichever timer reached the
        # mirror first.
        real_mirror = reporter.mirrored_summary
        interleaved = [False]

        def racing_mirror():
            result = real_mirror()
            if not interleaved[0]:
                interleaved[0] = True
                host_allowlist._flush_suppressed_summary()
            return result

        monkeypatch.setattr(reporter, "mirrored_summary", racing_mirror)
        clock[0] = 3626
        response = await client.get("/", headers={"Host": "later.example.com"})
        assert response.status == 421
        assert interleaved[0]
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert backend_summaries == []
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert len(console_summaries) == 1
        assert console_summaries[0].startswith(
            "Suppressed 2 host-refusal lines between "
        )
        assert reporter._lines.hour_suppressed_window() is None
        assert reporter.mirrored_summary() is None
        assert supervisor.host_policy.completed_windows_record_has(held[2])
        assert supervisor.host_policy.completed_windows_record_has(own[2])
        await settle()
        assert reporter.pending_reports() == []
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert backend_summaries == []
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert len(console_summaries) == 1
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_partly_claimed_merged_window_settles_its_unpaid_constituent_counts(
    tmp_path, monkeypatch, root_log, caplog
):
    """The backend's merged window can count two windows, its own minted one
    and a console's carried copy folded into it, when the console already
    paid the mirror of the first beside a window of its own: the console's
    line claimed the merged window's own identity, and the merged window's
    payment meets that claim with a folded constituent beside it that no
    line anywhere has named. The payment settles the two by identity rather
    than refusing them together: the claimed identity's counts are the
    console's line's already, and the folded one's counts are owed by the
    merged window, so the backend claims the folded identity alone and pays
    its counts as the one summary it owes, dropping only the counts the
    console's line paid. The pair's ceiling holds the settlement beside the
    console's line for the hour it set, and the folded counts wait for the
    ceiling to open with the window that holds them. The delivery that
    carried the folded window over
    had its answer lost, and the retries re-carry the unresolved copy until
    the backend's own payment completes the folded identity and the
    acknowledgement of the retry that lands names it, so the copy is
    resolved with the notice and nothing is carried after: every window's
    counts are summarized exactly once, the claimed one by the console's
    line and the folded one by the backend's, and no count dies beside a
    claim it never joined."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    answers = {"lost": False}
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        _body, _status, headers = deliver(form)
        if answers["lost"]:
            # The backend has taken the report in and folded the window it
            # carried, and the answer is lost all the same.
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend spends its hour's cap while it answers, the one past
        # the cap is held back into a window of the backend's own, and the
        # acknowledgement carries that window back: the console mirrors it.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR + 1):
            clock[0] = index
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        await settle()
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 1
        mirrored = reporter.mirrored_summary()
        assert mirrored is not None
        assert mirrored[2] == held[2]

        # The backend becomes unreachable, and three refusals while it
        # cannot be told are held back into a window of the console's own:
        # the merged hour budget the last acknowledgement carried is spent,
        # so no line is written and each refusal counts into the window.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        for index in range(3):
            clock[0] = 25 + index
            response = await client.get(
                "/", headers={"Host": f"down{index}.example.com"}
            )
            assert response.status == 421
        folded = reporter._lines.hour_suppressed_window()
        assert folded is not None
        assert folded[0] == 3
        assert folded[2] is not None
        assert folded[2] != held[2]

        # The backend answers again, and the first report reaches it
        # carrying the console's window, which folds into the backend's
        # earlier one: the merged window counts two constituents then, the
        # backend's own and the folded one. The answer is lost, so the
        # carried copy waits in flight and the notices stay pending, and a
        # repeat of a hostname the backend acknowledged opens a fresh
        # window of the console's own while the carried one is away.
        answers["lost"] = True
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        delivered.clear()
        reporter.wake_event().set()
        for _ in range(2000):
            if delivered and delivered[0].get("suppressed") == "3":
                break
            await asyncio.sleep(0.01)
        assert delivered[0].get("suppressed") == "3"
        assert delivered[0].get("suppressed_id") == folded[2]
        for _ in range(200):
            if reporter._carried is not None:
                break
            await asyncio.sleep(0.01)
        clock[0] = 31
        response = await client.get("/", headers={"Host": "up0.example.com"})
        assert response.status == 421
        own = reporter._lines.hour_suppressed_window()
        assert own is not None
        assert own[0] == 1
        assert own[2] != held[2]
        assert own[2] != folded[2]
        assert reporter._carried is not None
        assert reporter._carried[2] == folded[2]

        # Both windows' hours have run, and the console pays the mirrored
        # window and its own as the one summary they owe, claiming the
        # mirror's identity: the merged window the backend holds counts
        # that identity, so the console's line is the one that pays it.
        clock[0] = 3640
        response = await client.get("/", headers={"Host": "later.example.com"})
        assert response.status == 421
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert len(console_summaries) == 1
        assert console_summaries[0].startswith(
            "Suppressed 2 host-refusal lines between "
        )

        # The backend's merged window is due with one of its constituents
        # claimed by the console's summary, and the pair's ceiling holds
        # the settlement beside it: the console's own line landed within
        # the hour, so the settlement reserves the emission slot the way
        # every payment does and keeps every count it holds, the claimed
        # one's and the folded one's alike, until the hour has run.
        host_allowlist._flush_suppressed_summary()
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert backend_summaries == []
        assert recorder.hour_suppressed_window() is not None

        # Once the hour since the console's line has run, the ceiling
        # opens and the settlement pays the two by identity, dropping only
        # the claimed one's counts and paying the folded one's, so the
        # three lines the folded window counts keep their summary instead
        # of dying with the claim beside them.
        clock[0] = 3640 + supervisor.host_policy.HOUR_SECONDS + 1
        host_allowlist._flush_suppressed_summary()
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(backend_summaries) == 1
        assert "suppressed 3 host-refusal log lines" in backend_summaries[0]
        assert recorder.hour_suppressed_window() is None

        # The retry that finally reaches an answering backend is
        # acknowledged, and the acknowledgement names the folded identity
        # completed, the payment above: the carried copy is resolved with
        # it, the notices drain, and no report that follows carries any
        # window at all.
        answers["lost"] = False
        delivered.clear()
        await settle()
        assert reporter.pending_reports() == []
        carried_forms = [form for form in delivered if "suppressed" in form]
        assert len(carried_forms) == 1
        assert reporter._carried is None
        assert reporter.mirrored_summary() is None
        assert reporter._lines.hour_suppressed_window() is None
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert len(console_summaries) == 1
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(backend_summaries) == 1
        assert "suppressed 3 host-refusal log lines" in backend_summaries[0]
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_merged_mirror_claims_its_folded_constituents_with_it_under_the_one_owner(
    tmp_path, monkeypatch, root_log, caplog
):
    """The backend's merged window can count windows of its own beside one
    folded in from the console, and the acknowledgement that carries the
    merged window back names every constituent it counts, with the counts
    each contributed: the mirror the console holds stands for the whole
    aggregate, and the one claim the console takes on it covers every
    constituent, so the backend's own flush meets the proof on each of
    them, drops the copy it holds and logs nothing. The console then pays
    the aggregate and its own window as the one summary the pair owes,
    and every window's counts are summarized exactly once, in the one
    line: a claim that took only the merged window's own identity would
    leave the folded constituent's counts to the backend's flush, and the
    pair would log its line beside the console's, reporting the folded
    refusals twice over."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend spends its hour's cap while it answers, the one past
        # the cap is held back into a window of the backend's own, and the
        # acknowledgement carries that window back: the console mirrors it.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR + 1):
            clock[0] = index
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        await settle()
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 1
        mirrored = reporter.mirrored_summary()
        assert mirrored is not None
        assert mirrored[2] == held[2]

        # The backend becomes unreachable, and three repeats of hostnames
        # it already acknowledged are counted into a window of the
        # console's own: no report is due for them, so the window waits at
        # the console with the mirror beside it, holding counts no line
        # anywhere has named.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        for index in range(3):
            clock[0] = 25 + index
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        folded = reporter._lines.hour_suppressed_window()
        assert folded is not None
        assert folded[0] == 3
        assert folded[2] is not None
        assert folded[2] != held[2]
        assert reporter.pending_reports() == []

        # The backend answers again, and a fresh hostname's report reaches
        # it carrying the console's window, which folds into the backend's
        # earlier one: the merged window counts two constituents then, the
        # backend's own and the folded one, and the acknowledgement that
        # answers the report carries the merged window back with every
        # constituent it counts, so the console's mirror stands for the
        # whole aggregate. The fresh hostname's own refusal is held back
        # beside them, the backend's cap still spent within the hour.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        clock[0] = 28
        response = await client.get("/", headers={"Host": "later.example.com"})
        assert response.status == 421
        await settle()
        merged = recorder.hour_suppressed_window()
        assert merged is not None
        assert merged[0] == 5
        mirrored = reporter.mirrored_summary()
        assert mirrored is not None
        assert mirrored[0] == 5
        assert mirrored[2] == held[2]

        # A repeat of a hostname the backend acknowledged is skipped by
        # its reports, so the console counts it into a window of its own,
        # and the console holds the merged mirror beside it: the claim the
        # console takes on the one summary the pair owes covers every
        # constituent the mirror counts, the merged window's own identity
        # and the folded one's alike, before either hour runs.
        clock[0] = 31
        response = await client.get("/", headers={"Host": "up0.example.com"})
        assert response.status == 421
        own = reporter._lines.hour_suppressed_window()
        assert own is not None
        assert own[0] == 1
        assert own[2] != held[2]
        assert own[2] != folded[2]
        for _ in range(200):
            if supervisor.host_policy.completed_windows_record_has(folded[2]):
                break
            await asyncio.sleep(0.01)
        assert supervisor.host_policy.completed_windows_record_has(held[2])
        assert supervisor.host_policy.completed_windows_record_has(folded[2])
        assert reporter.mirrored_summary() is not None

        # Both windows' hours have run, and a refusal arrives: the console
        # pays its own window and the merged mirror as the one summary the
        # pair owes, the counts of every constituent added under the one
        # claim, and the payment completes each constituent on the record
        # the pair shares.
        clock[0] = 3640
        response = await client.get("/", headers={"Host": "witness.example.com"})
        assert response.status == 421
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert len(console_summaries) == 1
        assert console_summaries[0].startswith(
            "Suppressed 6 host-refusal lines between "
        )
        await settle()

        # The backend's merged window is due with the arrival's flush, and
        # the flush meets the console's claim on every constituent: the
        # copy the backend holds drops whole and nothing is logged beside
        # the console's one line, whichever timer reached the aggregate.
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert backend_summaries == []
        assert recorder.hour_suppressed_window() is None
        assert reporter.mirrored_summary() is None
        assert reporter._lines.hour_suppressed_window() is None
        assert supervisor.host_policy.completed_windows_record_has(held[2])
        assert supervisor.host_policy.completed_windows_record_has(folded[2])
        assert supervisor.host_policy.completed_windows_record_has(own[2])
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_backend_flush_between_the_claim_and_the_carry_keeps_the_mirrors_counts(
    tmp_path, monkeypatch, root_log, caplog
):
    """The console takes the claim on a mirrored window the moment it holds
    that window and one of its own, and its own window can leave in a
    report before the console pays: the backend's flush can land between
    the claim and the carry, and it meets the claim, drops the copy it
    holds and logs nothing, because the console owes the mirror's counts
    the one line it claimed them for. The carry hands the window the
    console still holds to the backend, and the answer that comes back
    carries no window the mirror ever stood for: the ownership the
    release returned has nowhere to land, so the mirror's counts stay
    the console's to pay, and the window the answer carries back overlaps
    them in the hour they count, so the pair's ceiling of one summary an
    hour joins the two into the one line the console owes at the earliest
    hour both came due, claimed whole before any line is logged, while
    the backend's flush meets the claim at its own due time and logs
    nothing, so every window's counts are summarized exactly once and
    the hour holds one summary, whichever layer's timer reached them."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend spends its hour's cap while it answers, the one past
        # the cap is held back into a window of the backend's own, and the
        # acknowledgement carries that window back: the console mirrors it.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR + 1):
            clock[0] = index
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        await settle()
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 1
        mirrored = reporter.mirrored_summary()
        assert mirrored is not None
        assert mirrored[2] == held[2]

        # A repeat of a hostname the backend acknowledged is skipped by its
        # reports, so the console counts it into a window of its own, one
        # that overlaps the mirrored hour and opens late in it, with its
        # own hour still to run when the mirrored one has run out: the
        # claim on the one summary the pair owes the two windows is taken
        # before either hour runs.
        clock[0] = 3550
        response = await client.get("/", headers={"Host": "up0.example.com"})
        assert response.status == 421
        own = reporter._lines.hour_suppressed_window()
        assert own is not None
        assert own[0] == 1
        assert own[2] != held[2]
        for _ in range(200):
            if supervisor.host_policy.completed_windows_record_has(held[2]):
                break
            await asyncio.sleep(0.01)
        assert supervisor.host_policy.completed_windows_record_has(held[2])
        assert reporter.mirrored_summary() is not None

        # The backend's flush lands between the claim and the carry: the
        # mirrored window's hour has run, and the flush meets the console's
        # claim, drops the copy it holds and logs nothing, because the one
        # summary the mirror owes is the claimer's to pay.
        clock[0] = 3630
        host_allowlist._flush_suppressed_summary()
        assert recorder.hour_suppressed_window() is None
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert backend_summaries == []
        assert reporter.mirrored_summary() is not None

        # A new hostname's refusal sends a report that carries the console's
        # own window over, its hour still to run: the claim is returned with
        # the window, and the backend, holding nothing since the flush, folds
        # the carried window into a fresh one of its own and holds it. The
        # answer that comes back carries that window, a window the mirror
        # never stood for, so the ownership the release returned has nowhere
        # to land: the mirror's counts keep their owner, and the console
        # owes them their one line.
        clock[0] = 3631
        response = await client.get("/", headers={"Host": "later.example.com"})
        assert response.status == 421
        await settle()
        carried_forms = [form for form in delivered if "suppressed" in form]
        assert len(carried_forms) == 1
        assert carried_forms[0].get("suppressed") == "1"
        assert carried_forms[0].get("suppressed_id") == own[2]
        fresh = recorder.hour_suppressed_window()
        assert fresh is not None
        assert fresh[0] == 1
        assert fresh[2] == own[2]
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert backend_summaries == []
        assert reporter._lines.hour_suppressed_window() is None

        # The console's own recorder holds nothing now, and the debt the
        # release carved joins the window the answer carried back: the two
        # overlap in the hour they count, so the one summary that hour owes
        # the pair is this console's, and the claim on the window the
        # answer named is taken before any line is logged, so the backend's
        # own flush meets the proof, drops the copy it holds and logs
        # nothing. Nothing pays inside the hour before both windows' hours
        # have run, and the pair's ceiling of one summary an hour holds:
        # the debt waits for the combine, however long the mirror's window
        # still has to run.
        for _ in range(200):
            if supervisor.host_policy.completed_windows_record_has(own[2]):
                break
            await asyncio.sleep(0.01)
        assert supervisor.host_policy.completed_windows_record_has(own[2])
        assert reporter._orphaned is not None
        assert reporter._lines.hour_suppressed_window() is None
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert console_summaries == []
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert backend_summaries == []

        # The earliest due time of the two windows runs the hour their
        # counts share: the combined line pays the debt's count beside the
        # mirror's at once, the only summary the hour holds, and the
        # console claims the debt's identities with the payment and
        # completes every identity the two windows carried.
        clock[0] = 7150
        for _ in range(200):
            if any(line.startswith("Suppressed") for line in lines):
                break
            await asyncio.sleep(0.01)
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert len(console_summaries) == 1
        assert console_summaries[0].startswith(
            "Suppressed 2 host-refusal lines between "
        )
        assert supervisor.host_policy.completed_windows_record_has(held[2])
        assert supervisor.host_policy.completed_windows_record_has(own[2])
        assert reporter._orphaned is None
        assert reporter._lines.hour_suppressed_window() is None
        assert reporter.mirrored_summary() is None

        # The backend's flush at the window's own due time logs nothing:
        # the record the console's claim and payment wrote names the window
        # paid, so the copy the backend held leaves with the proof, and the
        # hour holds the one summary the console logged, whichever layer's
        # timer reached the two windows first.
        host_allowlist._flush_suppressed_summary()
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert backend_summaries == []
        assert recorder.hour_suppressed_window() is None
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_queue_rollover_after_lost_acknowledgements_trims_the_evicted_notices_outcomes(
    tmp_path, monkeypatch, root_log, caplog
):
    """A notice whose delivery a backend took in and accounted, and whose
    answer was lost, keeps its place in the pending queue under the
    identity its report carries, and the record the pair shares keeps the
    outcome of that accounting, so the retries that follow name the
    refusal nowhere again. The queue is bounded, and a rollover that
    evicts the notice resolves it: nothing will ever deliver the identity
    again, and the outcome the lost answer left on the record leaves with
    it, because a record that keeps an evicted notice's outcome forever
    fills with the outcomes of notices the pair no longer holds, and the
    accounting bound that reconciles its marks against the record then
    reads the stale outcomes as notices still waiting and gives their
    places away, so a fresh notice's mark can leave before its own outcome
    is written and its retry counts its refusal again. The eviction trims
    the identity it drops instead."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(supervisor.host_policy, "REFUSED_HOSTS_LIMIT", 3)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        # The backend takes every report in and writes the notice's receipt
        # and outcome before it processes anything else, and its answer is
        # lost all the same, whichever delivery carries it.
        deliver(form)
        return web.Response(status=503)

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    losing_backend = TestClient(TestServer(backend))
    await losing_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        # The backend takes the notice in and accounts it, then loses the
        # answer: the refusal is named there, the outcome stands on the
        # record, and the notice keeps its place for the retries that meet
        # the outcome's proof and name nothing.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", losing_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        clock[0] = 0
        response = await client.get("/", headers={"Host": "lost.example.com"})
        assert response.status == 421
        for _ in range(6000):
            if delivered:
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert delivered
        lost_id = delivered[0]["notice"]
        assert supervisor.host_policy.notice_accounted_has(lost_id)
        assert "lost.example.com" in reporter._pending

        # The outage stops the deliveries, and a rollover of the queue
        # evicts the oldest waiting notice, the one whose answer was lost:
        # the eviction resolves it, and the outcome its lost answer left on
        # the record leaves with the identity, so the record holds the
        # outcomes of notices the pair still holds and nothing else.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        for _ in range(600):
            if reporter._in_flight is None:
                break
            await asyncio.sleep(0.01)
        assert reporter._in_flight is None
        for index in range(3):
            response = await client.get(
                "/", headers={"Host": f"fill{index}.example.com"}
            )
            assert response.status == 421
        assert "lost.example.com" not in reporter._pending
        assert len(reporter._pending) == 3
        assert not supervisor.host_policy.notice_accounted_has(lost_id)
    finally:
        await client.close()
        await losing_backend.close()


@pytest.mark.asyncio
async def test_a_notice_evicted_mid_delivery_reconciles_its_late_outcome_at_its_failure(
    tmp_path, monkeypatch, root_log, caplog
):
    """The queue's rollover can catch the notice whose delivery is still
    waiting for its answer, and the backend writes the notice's outcome
    while the delivery holds the queue's oldest place. The eviction leaves
    the notice to its delivery, and the failure that eventually reports
    the lost answer is the notice's last word: the outcome that arrived
    after the eviction reconciles with the notice there, so the record
    keeps no outcome for an identity nothing will ever deliver again,
    while the refusal the outcome named stays named, in the line the
    backend logged before its answer was lost."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(supervisor.host_policy, "REFUSED_HOSTS_LIMIT", 3)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    gate = {"hold": None}
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        deliver(form)
        if gate["hold"] is not None:
            # The backend has taken the report in and accounted the notice;
            # its answer waits, so the delivery the console holds in flight
            # waits with it past the eviction below.
            await gate["hold"].wait()
        return web.Response(status=503)

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    losing_backend = TestClient(TestServer(backend))
    await losing_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])
        monkeypatch.setattr(supervisor, "BACKEND_PORT", losing_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")

        # The notice's delivery is taken while the backend writes its
        # outcome, and the queue's rollover evicts the notice mid-delivery:
        # the eviction leaves it to the failure its delivery owes.
        gate["hold"] = asyncio.Event()
        clock[0] = 0
        response = await client.get("/", headers={"Host": "inflight.example.com"})
        assert response.status == 421
        for _ in range(600):
            if delivered and reporter._in_flight == "inflight.example.com":
                break
            await asyncio.sleep(0.01)
        assert reporter._in_flight == "inflight.example.com"
        inflight_id = delivered[0]["notice"]
        for _ in range(600):
            if supervisor.host_policy.notice_accounted_has(inflight_id):
                break
            await asyncio.sleep(0.01)
        assert supervisor.host_policy.notice_accounted_has(inflight_id)
        for index in range(3):
            response = await client.get(
                "/", headers={"Host": f"late{index}.example.com"}
            )
            assert response.status == 421
        assert reporter._in_flight_evicted
        assert "inflight.example.com" not in reporter._pending
        assert len(reporter._pending) == 3

        # The answer is lost with the connection, and the failure that
        # reports it resolves the notice the queue already evicted: the late
        # outcome reconciles with the notice there rather than staying on
        # the record for an identity nothing will ever deliver again.
        gate["hold"].set()
        for _ in range(600):
            if reporter._in_flight is None:
                break
            await asyncio.sleep(0.01)
        assert reporter._in_flight is None
        assert not supervisor.host_policy.notice_accounted_has(inflight_id)
    finally:
        await client.close()
        await losing_backend.close()


@pytest.mark.asyncio
async def test_a_suppressed_outage_refusals_first_failed_delivery_names_it_nowhere_again(
    tmp_path, monkeypatch, root_log, caplog
):
    """A refusal the console holds back while its backend cannot be told
    counts into the console's own window at the refusal itself, and the
    notice it queues carries the refusal under an identity of its own.
    The backend that comes back answers the recovered traffic, and the one
    send the held-back refusal's notice carries comes back refused: a
    production send that answers with a failure names nothing anywhere,
    and the failure path's fallback counted the notice's refusal again
    however counted the notice already was, so one refusal left one
    carried count beside one fresh count and the window the pair owed
    said two. The fallback keeps its accounting by the notice's identity
    now: a notice whose refusal the console already counted, at the
    refusal that queued it or at an earlier failure of the same notice,
    is counted nowhere again, and the one count the one refusal owes is
    the count the console's window holds."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        if form.get("host") == "held.example.com":
            # The one send the held-back refusal's notice carries comes
            # back refused, a failure of the exchange that names nothing
            # and records nothing.
            return web.Response(status=503)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    failing_backend = TestClient(TestServer(backend))
    await failing_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        # The outage holds the shared hour of lines back, the twenty the
        # refusals before this one spent, so the refusal after them is
        # held back and counts into the console's own window.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR):
            clock[0] = index
            response = await client.get(
                "/", headers={"Host": f"down{index}.example.com"}
            )
            assert response.status == 421
        clock[0] = 25
        response = await client.get("/", headers={"Host": "held.example.com"})
        assert response.status == 421
        window = reporter._lines.hour_suppressed_window()
        assert window is not None
        assert window[0] == 1
        named = [line for line in lines if line.startswith("Refused")]
        assert len(named) == supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR

        # The backend that comes back answers the recovered traffic and
        # refuses the one send the held-back refusal's notice carries: no
        # receipt, no outcome, no line of the console's either, because the
        # console already counted the refusal into the window its reports
        # carried over.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", failing_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for _ in range(6000):
            if any(form.get("host") == "held.example.com" for form in delivered):
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert any(form.get("host") == "held.example.com" for form in delivered)
        assert reporter._lines.hour_suppressed_window() is None
        assert "held.example.com" in reporter._pending
        held_id = [
            form for form in delivered if form.get("host") == "held.example.com"
        ][0]["notice"]
        assert not supervisor.host_policy.notice_accounted_has(held_id)
    finally:
        await client.close()
        await failing_backend.close()


@pytest.mark.asyncio
async def test_a_notice_recovered_past_its_line_bookkeepings_eviction_counts_nowhere_again(
    tmp_path, monkeypatch, root_log, caplog
):
    """A refusal the console held back is counted into its own window at
    the refusal itself, and the notice that carries it waits for the
    backend to answer. The line bookkeeping that would tell the backend
    the refusal is accounted is bounded by the hour and by its own bound,
    and refusals around the waiting notice evict the notice's host from
    it while the notice stays pending, so the recovery's report carries
    the window the console holds with no line time at all. Backend
    processing counted the notice's refusal again on the way in, because
    nothing but the line timestamps said the console had counted it, and
    one refusal reached the record as two counts. The report carries the
    notice's accounting state beside its identity now, independently of
    the line timestamps the hour can roll away, so the recovery records
    the hostname and increments nothing for a refusal the console's
    window already counts."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(supervisor.host_policy, "REFUSED_HOSTS_LIMIT", 8)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend names the hour's twenty refusals in lines while it
        # answers, so its own line cap is spent and the console holds the
        # pace of every hostname it named.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR):
            clock[0] = index
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        await settle()
        assert recorder.hour_suppressed_window() is None

        # The outage holds every following refusal back, because the lines
        # the backend logged spent the hour's budget the pair shares, so
        # each refusal counts into the console's own window: the twenty
        # fresh hostnames, the repeats of hostnames the backend
        # acknowledged, and one fresh hostname whose notice waits for the
        # recovery. The fresh refusals queue notices of their own, and the
        # refusals around the waiting one evict its host from the
        # console's line bookkeeping, bounded as it is, while the notice
        # keeps its place.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR):
            clock[0] = 30 + index * 0.1
            response = await client.get(
                "/", headers={"Host": f"down{index}.example.com"}
            )
            assert response.status == 421
        named = [line for line in lines if line.startswith("Refused")]
        assert named == []
        clock[0] = 32
        for index in range(6):
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        clock[0] = 33
        response = await client.get("/", headers={"Host": "held.example.com"})
        assert response.status == 421
        assert "held.example.com" in reporter._pending
        clock[0] = 34
        for index in range(6, 14):
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        window = reporter._lines.hour_suppressed_window()
        assert window is not None
        assert window[0] == 35
        assert reporter.line_time("held.example.com") is None

        # The recovery delivers the waiting notices, and the report the
        # held-back refusal's notice carries arrives with no line time at
        # all: the bookkeeping that held it is gone, and the notice's own
        # accounting state travels beside its identity instead, so the
        # backend records the hostname and counts nothing for a refusal
        # the window the report carries already counts.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        await settle()
        window = recorder.hour_suppressed_window()
        assert window is not None
        assert window[0] == 35
        held_forms = [
            form for form in delivered if form.get("host") == "held.example.com"
        ]
        assert len(held_forms) == 1
        assert "logged" not in held_forms[0]
        assert held_forms[0].get("notice_counted") == "1"
        assert "held.example.com" in recorder.recent(supervisor.host_policy.DAY_SECONDS)
        assert not supervisor.host_policy.notice_accounted_has(held_forms[0]["notice"])
        # The acknowledgement resolved the notice, so the record of
        # notices keeps no outcome for it: the delivery was answered and
        # the identity left the record with its resolution.
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_client_timeout_before_the_backend_accounting_writes_no_outcome_for_the_evicted_notice(
    tmp_path, monkeypatch, root_log, caplog
):
    """A delivery can give up on its answer before the backend ever took
    the report in: the client's own timeout ends the exchange while the
    backend's handler has not written a byte of the notice's facts, and
    the queue's bound can evict the notice in that same window, because
    a roll of newer refusals waits for nothing. The eviction resolved the
    notice, so the trim it made is the last word on the notice's life,
    and the backend's writes land after it: the receipt and the outcome
    that follow a timeout the console already reported once must find
    the notice's resolution in the record and write nothing, because an
    outcome that lands for an identity no delivery will ever carry again
    stays on the record with nothing to remove it, and the accounting
    bound that reconciles its marks against the record then reads the
    orphan as a notice still waiting, however many times the pair
    resolves notices the backend never answered. The naming of the
    refusal coordinates on the same decision: the console named it in
    the line its failure wrote, and the backend's late processing honors
    the resolution the eviction wrote under the lock the record's
    updates hold, so the pair keeps the one naming the refusal owes
    wherever its channels reached it first, and no second line joins the
    console's from the processing that followed the timeout."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(supervisor.host_policy, "REFUSED_HOSTS_LIMIT", 3)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        # The backend holds the report without processing it, and its
        # answer with it: the writes of the notice's facts happen only
        # once this row lets them, after the console's delivery has given
        # up on the answer, under the lock the record's updates hold,
        # beside whatever the eviction decided about the notice's life.
        await gate["hold"].wait()
        return web.Response(status=503)

    gate = {"hold": asyncio.Event()}
    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    losing_backend = TestClient(TestServer(backend))
    await losing_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])
        monkeypatch.setattr(supervisor, "BACKEND_PORT", losing_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")

        # The delivery is taken while the backend holds the report without
        # processing it, and the queue's rollover evicts the notice while
        # the delivery waits for an answer the backend has not begun to
        # build.
        clock[0] = 0
        response = await client.get("/", headers={"Host": "inflight.example.com"})
        assert response.status == 421
        for _ in range(600):
            if delivered and reporter._in_flight == "inflight.example.com":
                break
            await asyncio.sleep(0.01)
        assert reporter._in_flight == "inflight.example.com"
        inflight_id = delivered[0]["notice"]
        for index in range(3):
            clock[0] = 1 + index
            response = await client.get(
                "/", headers={"Host": f"late{index}.example.com"}
            )
            assert response.status == 421
        assert reporter._in_flight_evicted
        assert "inflight.example.com" not in reporter._pending
        assert len(reporter._pending) == 3

        # The client's own timeout ends the exchange with the backend
        # still holding the report: the failure reports a delivery whose
        # notice the queue already evicted, and the console names the
        # refusal in its own line, the only layer that saw it.
        for _ in range(1200):
            if reporter._in_flight is None:
                break
            await asyncio.sleep(0.01)
        assert reporter._in_flight is None
        assert any("inflight.example.com" in line for line in lines)
        assert not supervisor.host_policy.notice_accounted_has(inflight_id)

        # The backend takes the report in once the row lets it, after the
        # failure: the notice's resolution is already on the record the
        # pair shares, so the writes the backend would land find it and
        # write nothing, and no outcome of a notice nothing will ever
        # deliver again stays on the record.
        inflight_form = delivered[0]
        deliver(inflight_form)
        assert not supervisor.host_policy.notice_accounted_has(inflight_id)
        assert not supervisor.host_policy.notice_receipt_has(inflight_id)
        # The refusal keeps the one naming the pair owes it, counted over
        # both layers: the console's line named it at the failure, and the
        # backend's late processing, finding the notice's resolution on
        # the record, names it nowhere a second time, so the combined
        # count of the pair's lines for the refusal stays at one.
        backend_named = [
            message
            for message in root_log.messages
            if "refused a request" in message and "inflight.example.com" in message
        ]
        assert backend_named == []
        console_named = [line for line in lines if "inflight.example.com" in line]
        assert len(console_named) + len(backend_named) == 1
        gate["hold"].set()
    finally:
        await client.close()
        await losing_backend.close()


@pytest.mark.asyncio
async def test_a_retry_of_a_counted_notice_evicted_mid_delivery_counts_nowhere_again(
    tmp_path, monkeypatch, root_log, caplog
):
    """A notice whose first failed delivery counted its refusal into the
    console's own window holds that count for the whole of its life, the
    retry in flight included: the queue's bound can evict the notice
    while its next delivery waits for an answer, and the eviction once
    dropped the count the failure made with it, so the retry's own
    failure read the notice as one nothing had counted and counted the
    refusal again, one carried count beside one fresh count for a single
    refusal. The eviction leaves the delivery's accounting in place
    now, because the delivery the notice is still in resolves it: the
    failure or the acknowledgement that ends the delivery resolves the
    count with it, and one refusal keeps the one count the first
    failure made, carried wherever its report goes. The resolution
    clears the marks the notice held on every exit the failure takes,
    the counted notice's included, so a fresh refusal of the same
    hostname that arrives after the evicted notice's failure still
    counts its own first failure into the console's window anew: the
    marks live exactly as long as the notice they were counted for, and
    a fresh notice is owed everything of its own."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(supervisor.host_policy, "REFUSED_HOSTS_LIMIT", 3)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    mode = {"paced": "refuse"}
    gate = {"hold": None}
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def paced_answer(form):
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        if form.get("host") != "paced.example.com":
            return await paced_answer(form)
        if mode["paced"] == "hold":
            await gate["hold"].wait()
            return web.Response(status=503)
        if mode["paced"] == "refuse":
            return web.Response(status=503)
        return await paced_answer(form)

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # An outage spends the console's hour of lines and queues a roll of
        # notices the bound trims as the burst grows, so the recovery
        # starts from a console whose line budget is spent.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR):
            clock[0] = index
            response = await client.get(
                "/", headers={"Host": f"down{index}.example.com"}
            )
            assert response.status == 421
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        await settle()

        # The first failed delivery of the paced hostname's notice counts
        # its refusal into the console's own window, the hour's lines being
        # spent, and the count holds the notice's retries to it.
        clock[0] = 30
        response = await client.get("/", headers={"Host": "paced.example.com"})
        assert response.status == 421
        for _ in range(600):
            if reporter._last_failure is not None:
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert reporter._last_failure is not None
        window = reporter._lines.hour_suppressed_window()
        assert window is not None
        assert window[0] == 1
        paced_id = [
            form for form in delivered if form.get("host") == "paced.example.com"
        ][0]["notice"]

        # The retry is taken while the backend holds its answer, and the
        # roll of three fresh refusals evicts the notice mid-delivery: the
        # delivery still owns the count the first failure made.
        mode["paced"] = "hold"
        gate["hold"] = asyncio.Event()
        for _ in range(600):
            if reporter._in_flight == "paced.example.com":
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert reporter._in_flight == "paced.example.com"
        for index in range(3):
            clock[0] = 31 + index
            response = await client.get(
                "/", headers={"Host": f"roll{index}.example.com"}
            )
            assert response.status == 421
        assert reporter._in_flight_evicted
        assert "paced.example.com" not in reporter._pending

        # The held answer comes back a failure the backend never
        # processed, and the failure of the retry counts the refusal
        # nowhere again: the count the first failure made traveled with
        # the retry's report and stays the one count the refusal owes,
        # held for the answer the exchange lost, and the console's own
        # recorder holds nothing beside it.
        gate["hold"].set()
        for _ in range(600):
            if reporter._in_flight is None:
                break
            await asyncio.sleep(0.01)
        assert reporter._in_flight is None
        assert reporter._carried is not None
        assert reporter._carried[0] == 1
        assert reporter._lines.hour_suppressed_window() is None
        assert not any("paced.example.com" in line for line in lines)
        assert not supervisor.host_policy.notice_accounted_has(paced_id)

        # A fresh refusal of the same hostname queues a notice of its own,
        # and its first failed delivery counts its refusal into the
        # console's own window anew: the marks the evicted notice held
        # resolved with it at the failure that ended its delivery, so the
        # fresh notice's first failure reads as a first failure and the
        # hour's cap counts it once as suppressed, beside the one count the
        # carried window keeps for the refusal before it.
        mode["paced"] = "refuse"
        await settle()
        response = await client.get("/", headers={"Host": "paced.example.com"})
        assert response.status == 421
        assert reporter.pending_reports() == ["paced.example.com"]
        for _ in range(600):
            if reporter._lines.hour_suppressed_window() is not None:
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        window = reporter._lines.hour_suppressed_window()
        assert window is not None
        assert window[0] == 1
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_fresh_refusal_after_a_backend_restart_keeps_its_one_count_through_the_failed_first_delivery(
    tmp_path, monkeypatch, root_log, caplog
):
    """A hostname the backend named in a line of its own keeps that
    line's pace for the hour, and a fresh refusal of the hostname once
    the backend has restarted queues a notice that carries nothing of
    it: the line a backend logged is not a pace the console hands a
    fresh notice. The restarted backend can still refuse the first
    delivery, and the failure once stamped the console's line bookkeeping
    with a line no layer ever wrote, while the pace the old backend's
    line still held kept the retry accounting from counting anything,
    so the fresh refusal was named nowhere and counted nowhere, and the
    stamp the failure left kept the recovery's report folding a line
    that never existed, so the backend held the fresh refusal back from
    a line of its own as well. The failure counts the notice once as
    suppressed now, the way a held-back line is counted, and the
    bookkeeping remembers a line only when one was written, so the
    recovery records the hostname and the pair keeps the one count the
    console's window holds."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    refusing = {"first": False}
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        if refusing["first"] and form.get("host") == "paced.example.com":
            # The restarted backend refuses the first delivery of the fresh
            # notice without taking it in.
            return web.Response(status=503)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    old_backend = TestClient(TestServer(backend))
    await old_backend.start_server()
    fresh_backend = TestClient(TestServer(backend))
    await fresh_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend names the first refusal in a line of its own and
        # acknowledges the report, so the line's pace holds the hostname
        # for the hour on both sides of the pair.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", old_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        clock[0] = 10
        response = await client.get("/", headers={"Host": "paced.example.com"})
        assert response.status == 421
        await settle()
        assert reporter.pending_reports() == []

        # The backend restarts, the cooldown stamps lift with it, and the
        # fresh refusal queues a notice of its own: the restarted backend
        # refuses the first delivery without taking it in, and the failure
        # counts the fresh refusal once into the console's own window, the
        # hour's pace being spent on the line the old backend logged.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", fresh_backend.server.port)
        reporter.ready_to_deliver()
        refusing["first"] = True
        clock[0] = 20
        response = await client.get("/", headers={"Host": "paced.example.com"})
        assert response.status == 421
        assert reporter.pending_reports() == ["paced.example.com"]
        for _ in range(600):
            if reporter._last_failure is not None:
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert reporter._last_failure is not None
        window = reporter._lines.hour_suppressed_window()
        assert window is not None
        assert window[0] == 1
        assert not any("paced.example.com" in line for line in lines)

        # The recovery delivers the notice, and the report it carries holds
        # no line time the console never spent, beside the notice's own
        # accounting state: the backend records the hostname and counts
        # nothing for a refusal the console's window already counts, and
        # the pair keeps the one count the one refusal owes.
        refusing["first"] = False
        delivered.clear()
        await settle()
        paced_forms = [
            form for form in delivered if form.get("host") == "paced.example.com"
        ]
        assert len(paced_forms) == 1
        assert "logged" not in paced_forms[0]
        assert paced_forms[0].get("notice_counted") == "1"
        window = recorder.hour_suppressed_window()
        assert window is not None
        assert window[0] == 1
        assert reporter._lines.hour_suppressed_window() is None
        backend_named = [
            message
            for message in root_log.messages
            if "refused a request" in message and "paced.example.com" in message
        ]
        assert len(backend_named) == 1
    finally:
        await client.close()
        await old_backend.close()
        await fresh_backend.close()


def test_a_persistently_failing_notice_does_not_hold_a_later_notice_back(monkeypatch):
    """A delivery worker that takes the oldest waiting notice on every
    paced look asks the same failing one again and again, because a
    failed delivery leaves its notice pending and the oldest waiting
    entry is the one the failure just gave back: a later notice nobody
    has attempted waits behind every retry of the first, however long
    the backend refuses it, and a recovery can leave hostnames
    unattempted for hours behind one refused name. The take prefers
    work nobody has tried yet, and among the retries that remain the
    attempt that has waited longest, so one persistently failing notice
    holds no later notice behind its own retry pace. The queue's own
    order is untouched by the preference, so the eviction still drops
    the oldest waiting refusal first and the refusals keep their
    recency for the bound the queue keeps."""
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    clock = [0]
    reporter = supervisor._RefusalReporter(
        "/_supervisor/host_refusal", now=lambda: clock[0]
    )
    monkeypatch.setattr(supervisor, "BACKEND_PORT", 6767)
    monkeypatch.setattr(supervisor.host_policy, "REFUSED_HOSTS_LIMIT", 3)

    # Two fresh hostnames wait, and the worker takes the oldest one: the
    # backend refuses its report without taking it in, and the failure
    # leaves the notice pending behind its own pace.
    assert reporter.report_due("first.example.com") is True
    assert reporter.report_due("later.example.com") is True
    assert reporter.take_due_report() == "first.example.com"
    first_id = reporter.in_flight_notice_id()
    reporter.report_failed("first.example.com", first_id)
    assert reporter.pending_reports() == ["first.example.com", "later.example.com"]

    # The pace runs, and the next take looks for work nobody has tried:
    # the later notice is due at once, and the failing one has had its
    # attempt, so the later one goes out before any retry of the first.
    clock[0] += supervisor.RETRY_PACE_SECONDS + 1
    assert reporter.take_due_report() == "later.example.com"
    later_id = reporter.in_flight_notice_id()
    reporter.report_sent("later.example.com", later_id)
    assert reporter.pending_reports() == ["first.example.com"]

    # The first notice keeps its attempts to itself: a backend that
    # acknowledges everything but it still sees it tried again and again,
    # once per pace, and nothing else waits behind it now.
    for _ in range(3):
        clock[0] += supervisor.RETRY_PACE_SECONDS + 1
        assert reporter.take_due_report() == "first.example.com"
        assert reporter.in_flight_notice_id() == first_id
        reporter.report_failed("first.example.com", first_id)

    # The queue's own order keeps the refusals' recency for the eviction:
    # the roll past the bound drops the oldest waiting refusal first,
    # whichever attempt went out last.
    assert reporter.report_due("newer0.example.com") is True
    assert reporter.report_due("newer1.example.com") is True
    assert reporter.pending_reports() == [
        "first.example.com",
        "newer0.example.com",
        "newer1.example.com",
    ]
    assert reporter.report_due("newer2.example.com") is True
    assert reporter.pending_reports() == [
        "newer0.example.com",
        "newer1.example.com",
        "newer2.example.com",
    ]


def test_a_burst_of_never_sent_notices_leaves_no_resolutions_and_retired_ones_stay_bounded(
    tmp_path, monkeypatch
):
    """A queue that runs past its bound evicts notices no delivery has
    ever carried, and a burst of fresh hostnames can roll a thousand of
    them out while a handful wait: a notice the worker never took left no
    request byte anywhere, so no backend can hold its facts in flight and
    no late write of them can arrive, whatever the record of notices
    would refuse. The eviction once resolved every identity it dropped,
    so the burst filled the record with the resolutions of notices
    nothing will ever deliver, each eviction rewriting a file the pair's
    own bound had let grow an hour's worth at a time. The eviction
    resolves only the notices a delivery carried now, and the resolutions
    it does write are bounded beside everything else the pair keeps: the
    newest of the pair's own host bound survive on the retention span,
    and a roll of failing deliveries retires its own past before the
    record can outgrow the notices the pair still holds."""
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(supervisor.host_policy, "REFUSED_HOSTS_LIMIT", 3)
    monkeypatch.setattr(supervisor, "BACKEND_PORT", 6767)
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    clock = [0]
    reporter = supervisor._RefusalReporter(
        "/_supervisor/host_refusal", now=lambda: clock[0]
    )

    def read_the_notice_record():
        path = Path(supervisor.host_policy.notice_receipts_record_path())
        if not path.exists():
            return {}
        return json.loads(path.read_text())

    # A burst of never-sent notices runs the queue past its bound and rolls
    # the oldest out: the eviction drops a notice no delivery ever carried,
    # so the record the pair shares keeps nothing of it, neither a fact nor
    # the resolution that would refuse facts no backend can be holding.
    unsent_ids = []
    for index in range(4):
        assert reporter.report_due(f"unsent{index}.example.com") is True
        unsent_ids.append(reporter._pending_ids[f"unsent{index}.example.com"])
    assert reporter.pending_reports() == [
        "unsent1.example.com",
        "unsent2.example.com",
        "unsent3.example.com",
    ]
    assert read_the_notice_record() == {}

    # The waiting notices are acknowledged, clearing the queue for the
    # deliveries below.
    for _ in range(3):
        taken = reporter.take_due_report()
        assert taken is not None
        reporter.report_sent(taken, reporter.in_flight_notice_id())
    assert reporter.pending_reports() == []

    # Five notices are each taken for a delivery that fails, and the
    # queue's rollover evicts each one after its failure: a delivery
    # carried them, so the pair owes each the resolution that refuses the
    # writes a lost answer can let lag, and the resolutions age out of a
    # record that holds no more of them than the pair's own bound.
    sent_ids = []
    for index in range(5):
        host = f"sent{index}.example.com"
        assert reporter.report_due(host) is True
        notice_id = reporter._pending_ids[host]
        assert reporter.take_due_report() == host
        reporter.report_failed(host, notice_id)
        clock[0] += supervisor.RETRY_PACE_SECONDS + 1
        for roll in range(3):
            assert reporter.report_due(f"roll{index}-{roll}.example.com") is True
        assert host not in reporter.pending_reports()
        sent_ids.append(notice_id)
        for _ in range(3):
            taken = reporter.take_due_report()
            assert taken is not None
            reporter.report_sent(taken, reporter.in_flight_notice_id())
        assert reporter.pending_reports() == []
    record = read_the_notice_record()
    assert len(record) <= supervisor.host_policy.REFUSED_HOSTS_LIMIT
    assert all("resolved" in entry for entry in record.values())


def test_unmirrored_windows_keep_the_pairs_one_summary_an_hour(
    tmp_path, monkeypatch, root_log, caplog
):
    """Two windows whose identities differ and whose acknowledgements
    never travelled between the layers owe the pair one summary an hour
    all the same: an outage that lets no report out and no answer back
    leaves the console holding a window the backend never folded in and
    the backend holding one no acknowledgement ever mirrored, so neither
    layer can combine the two and each timer pays its own. The pair
    shares the emission times instead: whichever layer pays first writes
    the moment its line landed on the record the two processes share, and
    the other layer's payment waits for the ceiling to open, so the
    summaries the pair logs stay an hour apart however the outage split
    the counts, and the window that waits keeps its counts for the line
    that pays them."""
    from app import host_allowlist

    caplog.set_level(logging.INFO)
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
    clock = [0]

    # The backend's own recorder, with the paced flush stopped so the row
    # drives every payment itself.
    monkeypatch.setattr(
        host_allowlist, "start_summary_flushes", lambda *args, **kwargs: False
    )
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()

    # The pair's hour of lines is one shared budget: the console and the
    # backend draw from it turn by turn, the console on the outage's
    # refusals and the backend on its own, and once its lines are spent
    # the rest of each layer's refusals is held back and counted into a
    # window of its own, one no acknowledgement ever carried between the
    # two.
    reporter = supervisor._RefusalReporter(
        "/_supervisor/host_refusal", now=lambda: clock[0]
    )
    for index in range(15):
        clock[0] = index
        name = f"down{index}.example.com"
        reporter.note_line(name)
        reporter.report_due(name)
        clock[0] = 3400 + index
        host_allowlist.record_refusal(f"held{index}.example.com", config=config)
    window = reporter._lines.hour_suppressed_window()
    assert window is not None
    assert window[0] == 5
    console_opened = window[1]
    held = recorder.hour_suppressed_window()
    assert held is not None
    assert held[0] == 5
    backend_opened = held[1]

    # The console's window comes due first and pays its one summary, the
    # first line the pair logs for the hour the two windows count.
    clock[0] = console_opened + supervisor.host_policy.HOUR_SECONDS
    supervisor._print_due_refusal_summary(reporter)
    console_summaries = [line for line in lines if line.startswith("Suppressed")]
    assert len(console_summaries) == 1

    # The backend's own window comes due inside the hour that follows, and
    # the pair's ceiling holds it: no layer ever combined the two windows
    # and nothing transferred their ownership, so the one summary an hour
    # the pair owes names the second window's counts only once the ceiling
    # the console's emission set has opened, and the window keeps its
    # counts until then.
    clock[0] = backend_opened + supervisor.host_policy.HOUR_SECONDS
    host_allowlist._flush_suppressed_summary()
    backend_summaries = [
        message for message in root_log.messages if "host-refusal log lines" in message
    ]
    assert backend_summaries == []
    assert recorder.hour_suppressed_window() is not None

    # Once the hour since the console's emission has run, the ceiling
    # opens and the backend's own timer pays the window's one summary.
    clock[0] = console_opened + 2 * supervisor.host_policy.HOUR_SECONDS + 1
    host_allowlist._flush_suppressed_summary()
    backend_summaries = [
        message for message in root_log.messages if "host-refusal log lines" in message
    ]
    assert len(backend_summaries) == 1
    assert recorder.hour_suppressed_window() is None


@pytest.mark.asyncio
async def test_a_backend_dying_between_its_line_and_its_record_write_claims_the_windows_it_folds_in(
    tmp_path, monkeypatch, root_log, caplog
):
    """The backend folds the window a console's report carried into its
    own earlier one, and the merged window pays the one summary it owes at
    the arrival, claiming the payment before the line is logged. The
    claim names every window the merged one counts, its own minted identity
    and the folded-in one beside it, so the proof of the payment is on the
    record the two processes share before any line exists, and the write
    that would follow the line only renews it: a backend that dies between
    its line and that write leaves the payment proved all the same. The
    delivery that carried the folded window over has its answer lost with
    the backend, and the readiness that swears the restarted one in while
    the answer is still unresolved hands the console's copy to the record's
    decision: the claim the lost backend took drops the copy rather than
    hand it to a fresh backend that holds no record of the fold, the
    replay folds nothing in, and the six lines the merged window counts
    are summarized once, by the line the lost backend logged, and nowhere
    again."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    # The write that follows the backend's summary line never lands, the
    # way a process that dies between the two leaves nothing of the
    # second: the claim that precedes the line is the only proof of the
    # payment the pair keeps, and the restart below has nothing else to
    # reconcile the folded window on.
    def lost_with_the_backend(*_window_ids, **_kwargs):
        return None

    monkeypatch.setattr(
        host_allowlist, "record_completed_windows", lost_with_the_backend
    )

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)
    holding = [False]
    release = asyncio.Event()

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append((clock[0], form))
        _body, _status, headers = deliver(form)
        if holding[0]:
            # The answer this delivery waits on stays unresolved while the
            # backend it reached is lost and swapped for a fresh one.
            holding[0] = False
            await release.wait()
            return web.Response(status=503)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend answers while the console refuses: the reported
        # hostnames spend the backend's hour's cap of lines and the last one
        # is held back, which opens the backend's own suppressed window and
        # mints its identity at its first held-back line.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR + 1):
            clock[0] = index
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        await settle()
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 1
        assert reporter.mirrored_summary() is not None

        # The backend becomes unreachable, and this console spends its own
        # hour's cap of lines while it cannot be told, holding the rest back
        # into a window of its own, opened later than the backend's.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR + 5):
            clock[0] = 3700 + index
            response = await client.get(
                "/", headers={"Host": f"down{index}.example.com"}
            )
            assert response.status == 421
        console_lines = [line for line in lines if line.startswith("Refused")]
        assert len(console_lines) == supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR
        carried = reporter._lines.hour_suppressed_window()
        assert carried is not None
        assert carried[0] == 5
        carried_window = carried[2]
        delivered.clear()

        # The backend answers again, and the first report reaches it
        # carrying the console's window, which the backend folds into its
        # own earlier one. The merged window's hour has already run, so the
        # arrival's flush pays the one summary it owes, and the write that
        # would follow the line dies with the backend: only the claim
        # before the line proves the payment, naming both windows. The
        # answer is held unresolved while the backend is lost.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        holding[0] = True
        reporter.ready_to_deliver()
        for _ in range(2000):
            if delivered:
                break
            await asyncio.sleep(0.01)
        assert delivered
        assert int(delivered[0][1]["suppressed"]) == 5
        assert delivered[0][1]["suppressed_id"] == carried_window
        summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(summaries) == 1
        assert "suppressed 6 host-refusal log lines" in summaries[0]

        # The backend restarts with its memory of the windows gone, and
        # the readiness swears the fresh one in while the delivery's answer
        # is still unresolved, so the carried copy belongs to a generation
        # that is gone. The held answer fails, and the restore hands the
        # copy to the record's decision: the claim named the folded window
        # before the line was logged, so the copy is dropped rather than
        # carried to a backend that holds no record of the fold.
        restarted = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
        monkeypatch.setattr(host_allowlist, "_refusals", restarted)
        reporter.ready_to_deliver()
        delivered.clear()
        release.set()
        await settle()
        replays = [
            form
            for _at, form in delivered
            if "suppressed" in form or "suppressed_id" in form
        ]
        assert replays == []

        # The merged window's lines are summarized once, by the line the
        # lost backend logged, and nowhere again: the fresh backend folds
        # nothing in, past the folded window's hour, and this console emits
        # nothing of its own.
        clock[0] = 7400
        host_allowlist._flush_suppressed_summary()
        summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(summaries) == 1
        assert "suppressed 6 host-refusal log lines" in summaries[0]
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert console_summaries == []
        assert reporter.mirrored_summary() is None
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_repeats_of_a_pending_hostname_count_into_the_one_summary(
    tmp_path, monkeypatch, root_log, caplog
):
    """A hostname whose notice is still waiting is refused again and again:
    every repeat coalesces into the one waiting notice, so no delivery will
    ever tell any recorder about them, and the console that saw them counts
    each one into its own window, exactly once, at the refusal itself. The
    delivery of the one notice names the hostname once, and the repeats'
    hour pays the one summary the repeats owe, so thirty refusals of one
    hostname are one named line and one summary of twenty-nine."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)
    release = asyncio.Event()

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        await release.wait()
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend answers, and the first refusal of a hostname is
        # reported to it; its answer is held, so the notice stays pending.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        clock[0] = 0
        response = await client.get("/", headers={"Host": "often.example.com"})
        assert response.status == 421
        for _ in range(2000):
            if delivered:
                break
            await asyncio.sleep(0.01)
        assert delivered

        # The same hostname is refused twenty-nine more times while its
        # notice still waits: every repeat coalesces into it, and each one
        # is counted into the console's own window at the refusal itself.
        for index in range(29):
            clock[0] = 1 + index
            response = await client.get("/", headers={"Host": "often.example.com"})
            assert response.status == 421
        assert reporter.pending_reports() == ["often.example.com"]

        # The held answer lands, and the backend names the hostname exactly
        # once, the one line the pair owes for its first refusal.
        release.set()
        await settle()
        backend_lines = [
            message for message in root_log.messages if "refused a request" in message
        ]
        assert len(backend_lines) == 1
        assert [line for line in lines if line.startswith("Refused")] == []

        # The repeats' hour runs and the traffic stops: the worker's own
        # timer pays the one summary the twenty-nine repeats owe, which no
        # delivery ever told any recorder about.
        clock[0] = 3700
        for _ in range(200):
            if any(line.startswith("Suppressed") for line in lines):
                break
            await asyncio.sleep(0.01)
        summaries = [line for line in lines if line.startswith("Suppressed")]
        assert len(summaries) == 1
        assert summaries[0].startswith("Suppressed 29 host-refusal lines")
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert backend_summaries == []
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_a_burst_that_evicts_notices_still_counts_every_refusal(
    tmp_path, monkeypatch, root_log, caplog
):
    """A roll of hostnames longer than the pending queue's bound evicts the
    oldest notices before any delivery can tell the backend about them, and
    no coalesced repeat of a waiting hostname reaches a recorder through
    its notice either: while the backend answers, this console is the only
    recorder for those refusals, so it counts each one into its own window
    at the refusal itself, and the window is carried to the backend with
    the first report that lands. A thousand hostnames through the real
    notice route are therefore accounted once each, as a named line or as
    one count of the pair's one summary, and none is lost to the queue."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)
    holding = [True]
    release = asyncio.Event()

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append((clock[0], form))
        if holding[0]:
            # The first delivery's answer stays unresolved while the whole
            # burst is refused, so nothing is acknowledged and the pending
            # queue overflows.
            holding[0] = False
            await release.wait()
            return web.Response(status=503)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # A thousand hostnames are refused while the backend answers, with
        # the first delivery's answer held: the pending queue holds the
        # newest fifty of them and evicts the rest before any delivery can
        # tell the backend about them.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for index in range(1000):
            clock[0] = index
            response = await client.get("/", headers={"Host": f"h{index}.example.com"})
            assert response.status == 421
        assert (
            len(reporter.pending_reports())
            == supervisor.host_policy.REFUSED_HOSTS_LIMIT
        )
        delivered.clear()

        # The held answer fails, and the reports that follow carry the
        # window of every evicted refusal to the backend, which folds the
        # counts into its own.
        release.set()
        for _ in range(2000):
            if not reporter.pending_reports():
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert reporter.pending_reports() == []
        carried = [form for _at, form in delivered if "suppressed" in form]
        assert carried
        evicted = 1000 - 1 - supervisor.host_policy.REFUSED_HOSTS_LIMIT
        assert int(carried[0]["suppressed"]) == evicted

        # One more refusal, past the hour the counts opened in, makes the
        # backend's own flush pay the one summary the combined window owes.
        # Its notice waits out the hour's reporting bound the burst's fifty
        # acknowledgements spent, so the clock runs past that too.
        clock[0] = 3700
        response = await client.get("/", headers={"Host": "witness.example.com"})
        assert response.status == 421
        clock[0] += int(supervisor.host_policy.HOUR_SECONDS) + 10
        for _ in range(2000):
            if reporter.pending_reports() == []:
                break
            # The worker waits out the bound on its own clock, so it is
            # woken once the test's clock has run past it.
            reporter.wake_event().set()
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert reporter.pending_reports() == []

        # Every refusal of the burst is accounted exactly once: a named
        # line, on either console, or one count of the one summary the
        # pair paid. Nothing is lost to the queue's bound.
        named = len(
            [message for message in root_log.messages if "refused a request" in message]
        )
        named += len([line for line in lines if line.startswith("Refused")])
        summarized = sum(
            int(count)
            for count in re.findall(
                r"suppressed (\d+) host-refusal log lines", "\n".join(root_log.messages)
            )
        )
        summarized += sum(
            int(count)
            for count in re.findall(
                r"Suppressed (\d+) host-refusal lines", "\n".join(lines)
            )
        )
        assert named + summarized == 1001
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert len(backend_summaries) == 1
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert console_summaries == []
    finally:
        await client.close()
        await answering_backend.close()


def test_distinct_lines_sharing_one_timestamp_spend_a_slot_each(tmp_path, monkeypatch):
    """Two refusals can share one timestamp, and the lines written for them
    are still two lines: the report carries each line's stable identity
    beside its time, and the budget the answer folds into spends one slot
    per identity rather than one per distinct timestamp, so twenty lines
    that share one timestamp spend the hour's whole cap and not a single
    slot of it."""
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    clock = [500.0]
    front = supervisor.host_policy.BoundedRefusalRecorder(now=lambda: clock[0])
    for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR):
        assert front.note(f"front{index}.example.com") is True
    times = front.hour_line_times()
    assert len(times) == supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR
    assert len(set(times)) == 1

    backend = supervisor.host_policy.BoundedRefusalRecorder(now=lambda: clock[0])
    backend.merge_hour_lines(times, front.hour_line_ids())

    # The twenty lines spent the merged budget whole: a fresh refusal is
    # held back into the backend's own window, and a replay of the same
    # lines, identities and all, folds nothing further in.
    assert backend.note("fresh.example.com") is False
    assert backend.hour_suppressed_window()[0] == 1
    backend.merge_hour_lines(times, front.hour_line_ids())
    assert backend.note("later.example.com") is False
    assert backend.hour_suppressed_window()[0] == 2


def test_local_counts_keep_their_own_identity_beside_an_older_folded_window(
    tmp_path, monkeypatch
):
    """The window an hour holds can count refusals of the layer's own beside
    a window another layer carried in, and the earliest window's identity
    is the one the aggregate travels under, opened first as it was: the
    counts the layer's own refusals contribute keep an identity of their
    own beside it, minted at the window's first local count and kept
    through every fold, so a payment that finds the folded identity
    claimed elsewhere settles by identity and pays the local counts,
    however many of them arrived after the fold. A local count that rode
    the folded identity would drop with its claim and die unnamed, and
    the layer's own refusals would lose their summary beside a claim
    they never joined."""
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    clock = [0.0]
    recorder = supervisor.host_policy.BoundedRefusalRecorder(now=lambda: clock[0])
    for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR):
        clock[0] = index
        assert recorder.note(f"cap{index}.example.com") is True
    clock[0] = 21.0
    assert recorder.note("local0.example.com") is False
    local = recorder.hour_suppressed_window()
    assert local is not None
    assert local[0] == 1
    assert local[2] is not None
    local_id = local[2]

    # A window that opened earlier folds in: the aggregate travels under
    # the folded window's identity, the earliest of the two, and the local
    # counts keep their own contribution identity beside it.
    recorder.merge_summary(3, 10.0, "folded-window-id")
    merged = recorder.hour_suppressed_window()
    assert merged is not None
    assert merged[0] == 4
    assert merged[2] == "folded-window-id"

    # Another local refusal arrives after the fold, and the count it adds
    # joins the local contribution identity, not the identity of the
    # window that folded in.
    clock[0] = 22.0
    assert recorder.note("local1.example.com") is False
    assert recorder.hour_suppressed_window()[0] == 5

    # The folded identity is claimed elsewhere, by a payment another layer
    # made of the window it stands for: the window's hour runs, and the
    # take settles the two by identity, paying the local counts their one
    # summary and dropping only the counts the other layer's line paid.
    clock[0] = 4000.0
    assert supervisor.host_policy.claim_summary_payment("folded-window-id", 4000.0)
    summary = recorder.take_summary()
    assert summary is not None
    assert summary[0] == 2
    assert summary[1] == 10.0
    assert summary[3] == local_id
    assert recorder.completed_windows() == [local_id]
    assert recorder.hour_suppressed_window() is None


def test_a_notice_attempted_before_a_readiness_still_resolves_at_its_eviction(
    tmp_path, monkeypatch
):
    """Readiness clears the retry marker of every waiting notice, because
    the fresh backend knows none of them, and the marker the eviction read
    to tell a notice some delivery carried from one nothing ever sent was
    the same marker: a notice whose delivery was taken and whose backend
    then answered again read as never sent once readiness made it due, so
    the queue's rollover resolved it nowhere, and its unresolved outcome
    stayed on the record past every span the pair keeps, a fact of the
    pair's memory no boundary ever ended. The proof a delivery carried
    the notice is the notice's own mark now, one no readiness clears, so
    the eviction resolves the notice on the record and its outcome
    leaves with the resolution the way it does for a notice whose retry
    marker still stands."""
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(supervisor.host_policy, "REFUSED_HOSTS_LIMIT", 3)
    monkeypatch.setattr(supervisor, "BACKEND_PORT", 6767)
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    clock = [0]
    monkeypatch.setattr(supervisor.host_policy.time, "time", lambda: clock[0])
    reporter = supervisor._RefusalReporter(
        "/_supervisor/host_refusal", now=lambda: clock[0]
    )

    def read_the_notice_record():
        path = Path(supervisor.host_policy.notice_receipts_record_path())
        if not path.exists():
            return {}
        return json.loads(path.read_text())

    # The worker takes the notice for a delivery and the backend accounts
    # the refusal it carries: the outcome stands on the record the pair
    # shares, held for the whole life of the notice.
    host = "attempted.example.com"
    assert reporter.report_due(host) is True
    notice_id = reporter._pending_ids[host]
    assert reporter.take_due_report() == host
    assert supervisor.host_policy.record_notice_accounted(notice_id, clock[0])

    # The delivery fails with the answer lost: the notice keeps its place
    # in the queue, and the refusal stays named at the backend alone.
    reporter.report_failed(host, notice_id)
    assert supervisor.host_policy.notice_accounted_has(notice_id)

    # The backend answers again: readiness clears the retry marker of
    # every waiting notice to make them due at once, and the attempted
    # notice reads never sent to the queue's own bookkeeping from that
    # moment.
    reporter.ready_to_deliver()

    # A roll of fresh refusals runs the queue past its bound and the
    # readiness-cleared notice out of it: the delivery that carried it is
    # a fact of its life the take marked, so the eviction resolves the
    # notice on the record the pair shares.
    for index in range(3):
        assert reporter.report_due(f"roll{index}.example.com") is True
    assert host not in reporter.pending_reports()
    record = read_the_notice_record()
    assert isinstance(record.get(notice_id, {}).get("resolved"), (int, float))

    # The resolution ends the notice's facts: past the retention span the
    # pair keeps for them, the next write ages the entry out, and no
    # unresolved outcome of a notice nothing will ever deliver again
    # outlives the pair's own memory of it.
    clock[0] += supervisor.host_policy.CARRY_RETENTION_SECONDS + 1
    supervisor.host_policy.record_notice_receipt("a-fresh-notice", clock[0])
    record = read_the_notice_record()
    assert notice_id not in record


def test_two_timers_deciding_in_one_moment_reserve_the_one_emission_slot(
    tmp_path, monkeypatch
):
    """Both processes can come to the moment their windows are due
    together, the backend's paced flush and the console's own aggregate,
    each holding a window no acknowledgement ever carried between the
    layers, so no claim the pair shares can decide between them and the
    ceiling of one summary an hour is the only coordinate. The ceiling's
    read and the record's write were two steps, so a decision that read
    the record before the other layer's line landed paid beside it
    anyway, and the two windows the hour counted were named in two lines
    the pair's one summary an hour does not allow. The reservation is one
    step with the decision now, on the lock the record's updates hold:
    whichever timer decides first takes the slot with it, and the
    decision that comes second meets the moment the first wrote, keeps
    its counts and waits for the hour to run."""
    from app import host_allowlist

    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(
        host_allowlist, "start_summary_flushes", lambda *args, **kwargs: False
    )
    clock = [0.0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    reporter = supervisor._RefusalReporter(
        "/_supervisor/host_refusal", now=lambda: clock[0]
    )

    # The pair's hour of lines is one shared budget: the two layers draw
    # from it turn by turn, the console's refusals and the backend's own,
    # and once its lines are spent the rest of each layer's refusals is
    # held back and counted into a window of its own, and no
    # acknowledgement ever carried either window between the two.
    for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR // 2 + 2):
        clock[0] = float(index)
        reporter.note_line(f"front{index}.example.com")
        recorder.note(f"held{index}.example.com")
    clock[0] = float(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR)
    console_window = reporter._lines.hour_suppressed_window()
    backend_window = recorder.hour_suppressed_window()
    assert console_window is not None
    assert backend_window is not None
    assert console_window[2] != backend_window[2]
    assert console_window[0] == 2
    assert backend_window[0] == 2

    # Both windows come due at the same moment and both timers decide
    # inside it: the console's take comes first, and the backend's
    # decision follows before the console's line has landed anywhere,
    # meeting the reservation the console's decision took and holding its
    # own line back with every count it keeps.
    clock[0] = (
        float(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR)
        + supervisor.host_policy.HOUR_SECONDS
    )
    console_summary = reporter.take_summary()
    assert console_summary is not None
    backend_summary = recorder.take_summary()
    assert backend_summary is None
    assert recorder.hour_suppressed_window() is not None

    # Once the hour since the console's reservation has run, the backend's
    # own timer pays the window its counts still hold, the second summary
    # of the two an hour after the first.
    clock[0] += supervisor.host_policy.HOUR_SECONDS + 1
    backend_summary = recorder.take_summary()
    assert backend_summary is not None
    assert backend_summary[0] == 2
    assert recorder.hour_suppressed_window() is None


def test_a_partial_settlement_waits_for_the_pairs_ceiling_with_it(
    tmp_path, monkeypatch, root_log, caplog
):
    """A window that settles by identity pays counts the other layer's
    claim left unnamed, and the settlement used to step past the pair's
    ceiling on the way: a line another layer logged within the hour held
    every whole window's payment back, and the settlement paid its unpaid
    constituent counts beside it anyway, so the pair's one summary an
    hour named two lines inside one. The settlement reserves the
    emission slot the way every payment path does now, and a ceiling
    another line set holds it too: the window keeps every count it
    holds, the claimed one's and its own alike, until the hour has run
    and the next paced look settles and pays."""
    from app import host_allowlist

    caplog.set_level(logging.INFO)
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(
        host_allowlist, "start_summary_flushes", lambda *args, **kwargs: False
    )
    clock = [0.0]

    # Another layer's window pays the hour's first line, and its moment
    # lands on the record of emission moments the pair shares.
    other = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR // 2):
        clock[0] = 300.0 + index
        assert other.note(f"first{index}.example.com") is True
    clock[0] = 320.0
    # The hostname's own line for the hour is spent, so the budget holds
    # this one back and the window opens on it.
    assert other.note("first0.example.com") is False
    assert other.hour_suppressed_window() is not None
    monkeypatch.setattr(host_allowlist, "_refusals", other)
    clock[0] = 320.0 + supervisor.host_policy.HOUR_SECONDS
    host_allowlist._flush_suppressed_summary()
    first_line = [
        message for message in root_log.messages if "host-refusal log lines" in message
    ]
    assert len(first_line) == 1

    # The recorder's window counts a folded window another layer's payment
    # claimed beside the counts of its own, and both windows' hours have
    # run when the take comes: the whole claim fails on the folded
    # identity, and the payment would settle the local counts by identity.
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR // 2):
        clock[0] = float(index)
        assert recorder.note(f"cap{index}.example.com") is True
    clock[0] = 21.0
    assert recorder.note("local0.example.com") is False
    local = recorder.hour_suppressed_window()
    assert local is not None
    assert local[2] is not None
    recorder.merge_summary(3, 10.0, "folded-window-id")
    clock[0] = 22.0
    assert recorder.note("local1.example.com") is False
    assert recorder.hour_suppressed_window()[0] == 5
    assert supervisor.host_policy.claim_summary_payment("folded-window-id", 3930.0)

    # The settlement is due inside the hour the first line set, and the
    # ceiling holds it: no second line joins the hour's first, and the
    # window keeps the counts the settlement would have paid.
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    clock[0] = 4000.0
    host_allowlist._flush_suppressed_summary()
    summaries = [
        message for message in root_log.messages if "host-refusal log lines" in message
    ]
    assert len(summaries) == 1
    assert recorder.hour_suppressed_window() is not None

    # Once the hour since the first line has run, the settlement takes the
    # slot and pays the local counts their one summary, dropping only the
    # counts the folded identity's claim already paid.
    clock[0] = 320.0 + 2 * supervisor.host_policy.HOUR_SECONDS + 1
    host_allowlist._flush_suppressed_summary()
    summaries = [
        message for message in root_log.messages if "host-refusal log lines" in message
    ]
    assert len(summaries) == 2
    assert "suppressed 2 host-refusal log lines" in summaries[1]
    assert recorder.hour_suppressed_window() is None


@pytest.mark.asyncio
async def test_a_client_timeout_on_a_pending_notice_keeps_the_refusal_named_once(
    tmp_path, monkeypatch, root_log, caplog
):
    """A delivery can give up on its answer while its notice still waits
    in the queue: the client's own timeout ends the exchange and the
    notice keeps its place, because the backend that took the report in
    owes the acknowledgement the loss ate. The console names the refusal
    in the line its failure writes, the only layer that saw it so far,
    and the naming is claimed on the record of notices the pair shares,
    under the same lock the backend's own accounting claims its naming:
    the late processing that follows the timeout meets the claim and
    names the refusal nowhere a second time, and the retry that follows
    the notice carries a refusal the pair has named once already,
    whichever layer reached it first."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        # The backend holds the report without processing it, and its
        # answer with it: the writes of the notice's facts happen only
        # once this row lets them, after the console's delivery has given
        # up on the answer, so the late processing lands under the lock
        # the record's updates hold, beside whatever the failure decided
        # about the naming.
        await gate["hold"].wait()
        _body, _status, headers = deliver(form)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    gate = {"hold": asyncio.Event()}
    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    slow_backend = TestClient(TestServer(backend))
    await slow_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])
        monkeypatch.setattr(supervisor, "BACKEND_PORT", slow_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")

        # The delivery is taken while the backend holds the report without
        # processing it, and the notice stays pending: the queue holds
        # nothing else, so no rollover reaches its bound while the answer
        # is unresolved.
        clock[0] = 0
        response = await client.get("/", headers={"Host": "pending.example.com"})
        assert response.status == 421
        for _ in range(600):
            if delivered and reporter._in_flight == "pending.example.com":
                break
            await asyncio.sleep(0.01)
        assert reporter._in_flight == "pending.example.com"
        pending_id = delivered[0]["notice"]
        assert reporter.pending_reports() == ["pending.example.com"]

        # The client's own timeout ends the exchange with the backend
        # still holding the report: the failure leaves the notice pending,
        # and the console names the refusal in its own line, the only
        # layer that saw it, claiming the naming on the record the pair
        # shares under the lock the backend's own accounting holds.
        for _ in range(1200):
            if reporter._in_flight is None:
                break
            await asyncio.sleep(0.01)
        assert reporter._in_flight is None
        assert reporter.pending_reports() == ["pending.example.com"]
        assert any("pending.example.com" in line for line in lines)
        assert supervisor.host_policy.notice_accounted_has(pending_id)

        # The backend takes the report in once the row lets it, after the
        # failure: the late processing meets the naming the console's
        # failure claimed and writes no line of its own, so the refusal
        # keeps the one naming the pair owes it and the record holds the
        # claim under the notice that is still on its way.
        pending_form = delivered[0]
        deliver(pending_form)
        backend_named = [
            message
            for message in root_log.messages
            if "refused a request" in message and "pending.example.com" in message
        ]
        console_named = [line for line in lines if "pending.example.com" in line]
        assert len(console_named) + len(backend_named) == 1

        # The retry that follows reaches the backend and its
        # acknowledgement resolves the notice, and the pair's one naming of
        # the refusal stands on the record with the resolution: no second
        # line joins the console's from either layer.
        gate["hold"].set()
        for _ in range(6000):
            if reporter.pending_reports() == []:
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert reporter.pending_reports() == []
        assert supervisor.host_policy.notice_named_elsewhere(pending_id)
        backend_named = [
            message
            for message in root_log.messages
            if "refused a request" in message and "pending.example.com" in message
        ]
        console_named = [line for line in lines if "pending.example.com" in line]
        assert len(console_named) + len(backend_named) == 1
    finally:
        await client.close()
        await slow_backend.close()


@pytest.mark.asyncio
async def test_a_supervisor_restart_recovers_the_mirror_claim_it_left_unpaid(
    tmp_path, monkeypatch, root_log, caplog
):
    """The console takes the claim on the mirror's identities as soon as
    it holds both windows, before either hour runs, and the claim is a
    promise: the one summary the two windows owe is this console's to
    pay, and the backend's own timer meets the proof and drops the copy
    it holds. A supervisor that restarts before the payment loses every
    fact of the promise its memory held, and the claim used to read as a
    payment's proof, so the restarted console held nothing, the backend
    held nothing, and the counts the mirror carried were named nowhere.
    The claim is an ownership held apart from a completed payment on the
    record the pair shares now, carrying the window's own facts beside
    the decision, so the console that replaces the lost one reads the
    unpaid ownership back, pays the one summary it owes once its hour
    has run, and the payment completes the identities on the record: the
    pair keeps the one summary the mirror owed, whichever process came
    to hold its debt."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(
        host_allowlist, "start_summary_flushes", lambda *args, **kwargs: False
    )
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend spends its hour's cap while it answers, the one past
        # the cap is held back into the backend's own window, and the
        # acknowledgement mirrors it back to the console.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR + 1):
            clock[0] = index
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        await settle()
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 1
        mirrored = reporter.mirrored_summary()
        assert mirrored is not None
        assert mirrored[2] == held[2]

        # A repeat of a hostname the backend acknowledged opens the
        # console's own overlapping window, and the console takes the
        # claim on the mirror's identities before either hour runs: the
        # entries the claim writes hold the window's facts beside the
        # decision, an ownership the payment has not completed.
        clock[0] = 25
        response = await client.get("/", headers={"Host": "up0.example.com"})
        assert response.status == 421
        own = reporter._lines.hour_suppressed_window()
        assert own is not None
        assert own[0] == 1
        assert reporter.pending_reports() == []
        for _ in range(200):
            if supervisor.host_policy.completed_windows_record_has(held[2]):
                break
            await asyncio.sleep(0.01)
        assert supervisor.host_policy.completed_windows_record_has(held[2])

        def read_the_windows_record():
            path = Path(supervisor.host_policy.completed_windows_record_path())
            if not path.exists():
                return {}
            return json.loads(path.read_text())

        # The supervisor restarts before the payment: the worker the lost
        # process ran is gone with it, and a fresh console holds none of
        # the memory it held. The claim it left behind is the only
        # surviving record of the unpaid ownership, and the entries hold
        # the mirror's facts, the counts it owes and the moment its window
        # opened, beside the decision.
        await reporter.stop_drain()
        restarted = supervisor._RefusalReporter(
            "/_supervisor/host_refusal", now=lambda: clock[0]
        )
        entry = read_the_windows_record().get(held[2])
        assert isinstance(entry, dict)
        assert entry["count"] == 1
        assert entry["ids"] == [held[2]]

        # The restarted console reads the unpaid ownership back on its
        # first look and pays the one summary the mirror owes once its
        # hour has run, completing the identities the claim holds on the
        # record with the payment rather than claiming them again.
        clock[0] = 3640
        supervisor._print_due_refusal_summary(restarted)
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert len(console_summaries) == 1
        assert console_summaries[0].startswith(
            "Suppressed 1 host-refusal lines between "
        )
        assert restarted._recovered is None
        assert isinstance(read_the_windows_record()[held[2]], (int, float))

        # The backend's own flush meets the payment the restarted console
        # logged and drops the copy it holds, logging nothing beside the
        # one line the pair owes the mirror's counts.
        host_allowlist._flush_suppressed_summary()
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert backend_summaries == []
        assert recorder.hour_suppressed_window() is None
    finally:
        await client.close()
        await answering_backend.close()


def test_two_timers_capturing_different_moments_hold_the_one_summary_an_hour(
    tmp_path, monkeypatch
):
    """Both processes can reach the moment their windows are due with the
    two captures taken apart, the backend's flush holding the newer
    moment and the console's aggregate holding one captured before it:
    the ceiling's reservation used to read a moment newer than the
    capture as no proof at all, so the older capture read the hour the
    newer timer's line had just opened as an open one and paid beside it,
    and the pair named two lines inside the one summary an hour it keeps.
    The reservation holds a moment newer than the capture back as well
    now, whichever side of the capture it landed on: the older timer
    meets the moment the newer one wrote and keeps its counts until the
    hour has run, so the two lines the two windows owe stay an hour
    apart however far apart the two captures were."""
    from app import host_allowlist

    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(
        host_allowlist, "start_summary_flushes", lambda *args, **kwargs: False
    )
    clock = [0.0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    reporter = supervisor._RefusalReporter(
        "/_supervisor/host_refusal", now=lambda: clock[0]
    )

    # The pair's hour of lines is one shared budget: the two layers draw
    # from it turn by turn, the console's refusals and the backend's own,
    # and once its lines are spent the rest of each layer's refusals is
    # held back and counted into a window of its own, and no
    # acknowledgement ever carried either window between the two.
    for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR // 2 + 2):
        clock[0] = float(index)
        reporter.note_line(f"front{index}.example.com")
        recorder.note(f"held{index}.example.com")
    clock[0] = float(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR)
    console_window = reporter._lines.hour_suppressed_window()
    backend_window = recorder.hour_suppressed_window()
    assert console_window is not None
    assert backend_window is not None
    assert console_window[2] != backend_window[2]
    assert console_window[0] == 2
    assert backend_window[0] == 2

    # The backend's timer captured the newer moment and runs first: its
    # line lands, and the moment joins the record of emission moments the
    # pair shares.
    newer = (
        float(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR)
        + supervisor.host_policy.HOUR_SECONDS
        + 100.0
    )
    clock[0] = newer
    backend_summary = recorder.take_summary()
    assert backend_summary is not None
    assert backend_summary[0] == 2

    # The console's timer captured its moment before the backend's and
    # runs second: the pair's newest line opened the hour inside this
    # very payment, and the reservation holds this line back with every
    # count it keeps rather than let the older capture read the hour as
    # open.
    older = (
        float(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR)
        + supervisor.host_policy.HOUR_SECONDS
    )
    clock[0] = older
    console_summary = reporter.take_summary()
    assert console_summary is None
    assert reporter._lines.hour_suppressed_window() is not None

    # Once the hour since the pair's newest line has run, the console's
    # timer pays the window its counts still hold, the second summary of
    # the two an hour after the first.
    clock[0] = newer + supervisor.host_policy.HOUR_SECONDS + 1.0
    console_summary = reporter.take_summary()
    assert console_summary is not None
    assert console_summary[0] == 2
    assert reporter._lines.hour_suppressed_window() is None


@pytest.mark.asyncio
async def test_a_console_failure_claiming_behind_a_landed_backend_accounting_names_nothing(
    tmp_path, monkeypatch, root_log, caplog
):
    """A delivery can fail while the backend's own accounting of the very
    report is completing: the two turns overlap, the console's failure
    reads the record the moment before the backend's outcome lands, and
    the fallback used to count and write its line first and claim the
    naming after, ignoring the claim the record refused, so one refusal
    was named in a backend line and a console line beside it. The claim
    comes first now, before the failure counts anything: a record that
    assigns the naming elsewhere suppresses the console's accounting
    entirely, no line, no suppressed count and no slot of the hour, and
    the refusal keeps the one naming the pair owes it, whichever channel
    completed first."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    sends = {}
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    def landing_named_elsewhere(notice_id, path=None):
        """The backend's accounting completes inside the very read the
        console's failure makes of the record, the way the two processes'
        turns can overlap for real: the read answers what the record held
        when it began, and the outcome lands behind it under the lock."""
        deliver(delivered[0])
        return False

    monkeypatch.setattr(
        supervisor.host_policy, "notice_named_elsewhere", landing_named_elsewhere
    )

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        host = form.get("host")
        sends[host] = sends.get(host, 0) + 1
        if sends[host] >= 2:
            # The retry that follows the failure reaches a backend that
            # answers, and its acknowledgement resolves the notice.
            return web.Response(
                status=204, headers={supervisor.TOKEN_HEADER: "the-supervisor-token"}
            )
        # The first exchange fails, with the backend's processing of the
        # report completing behind it.
        return web.Response(status=503)

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    failing_backend = TestClient(TestServer(backend))
    await failing_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])
        monkeypatch.setattr(supervisor, "BACKEND_PORT", failing_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")

        # The refusal queues its notice and the worker takes its delivery,
        # and the exchange fails at once, with the backend's processing of
        # the report completing behind the failure's read of the record.
        clock[0] = 0
        response = await client.get("/", headers={"Host": "racing.example.com"})
        assert response.status == 421
        for _ in range(600):
            if delivered and reporter._in_flight is None:
                break
            await asyncio.sleep(0.01)
        assert delivered
        assert reporter._in_flight is None
        pending_id = delivered[0]["notice"]
        assert reporter.pending_reports() == ["racing.example.com"]

        # The exchange fails while the backend's accounting lands behind
        # the failure's read: the pair's one naming of the refusal is the
        # backend's line, and the console's failure, its claim refused by
        # the outcome the record now holds, writes nothing of its own.
        for _ in range(1200):
            if reporter._in_flight is None:
                break
            await asyncio.sleep(0.01)
        assert reporter._in_flight is None
        backend_named = [
            message
            for message in root_log.messages
            if "refused a request" in message and "racing.example.com" in message
        ]
        console_named = [line for line in lines if "racing.example.com" in line]
        assert len(console_named) + len(backend_named) == 1
        assert console_named == []
        assert reporter._lines.hour_suppressed_window() is None
        assert pending_id not in reporter._accounted_notices
        assert supervisor.host_policy.notice_accounted_has(pending_id)

        # The retry that follows reaches the answering backend and its
        # acknowledgement resolves the notice, and no second naming joins
        # the one that stands from either layer.
        for _ in range(6000):
            if reporter.pending_reports() == []:
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert reporter.pending_reports() == []
        backend_named = [
            message
            for message in root_log.messages
            if "refused a request" in message and "racing.example.com" in message
        ]
        console_named = [line for line in lines if "racing.example.com" in line]
        assert len(console_named) + len(backend_named) == 1
    finally:
        await client.close()
        await failing_backend.close()


@pytest.mark.asyncio
async def test_stale_acknowledgements_resolve_the_identities_no_pending_notice_holds(
    tmp_path, monkeypatch, root_log, caplog
):
    """An acknowledgement can answer a delivery whose notice the pending
    queue no longer holds: the queue evicted the notice while the answer
    waited, and the two shapes of that answer, the one from the
    generation a readiness swapped out behind it and the one the live
    backend gave for a notice a fresh refusal has since replaced, both
    used to clear the delivery and leave the evicted notice's marks
    behind. The attempted mark and the counted mark stayed for an
    identity nothing will ever deliver again, and a probe's queue of
    fifty pending notices carried sixty tracked ones. Both shapes resolve
    the marks with the delivery now, the way the eviction and the
    acknowledgement of a notice the queue still holds resolve them, so
    the identities this console tracks are the ones the queue still
    holds, whichever generation answered the delivery."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(supervisor.host_policy, "REFUSED_HOSTS_LIMIT", 3)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    delivered = []
    sends = {}
    gate = {"hold": None}

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        host = form.get("host")
        sends[host] = sends.get(host, 0) + 1
        hold = host == "stale.example.com" or (
            host == "fresh.example.com" and sends[host] >= 2
        )
        if hold and gate["hold"] is not None:
            # The answer the console's delivery waits on is held until the
            # row lets it go, so the queue can evict the notice and a
            # readiness can swap the generation while it waits.
            await gate["hold"].wait()
            return web.Response(
                status=204, headers={supervisor.TOKEN_HEADER: "the-supervisor-token"}
            )
        return web.Response(status=503)

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    holding_backend = TestClient(TestServer(backend))
    await holding_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")

        # The outage queues a refusal this console counts at the refusal
        # itself, and the backend that comes up takes the notice's report
        # while its answer is held: the take marks the notice attempted,
        # and the counted mark the outage left holds its refusal once.
        gate["hold"] = asyncio.Event()
        monkeypatch.setattr(supervisor, "BACKEND_PORT", None)
        clock[0] = 0
        response = await client.get("/", headers={"Host": "stale.example.com"})
        assert response.status == 421
        stale_id = reporter._pending_ids["stale.example.com"]
        assert stale_id in reporter._accounted_notices
        monkeypatch.setattr(supervisor, "BACKEND_PORT", holding_backend.server.port)
        for _ in range(600):
            if delivered and reporter._in_flight == "stale.example.com":
                break
            await asyncio.sleep(0.01)
        assert reporter._in_flight == "stale.example.com"
        assert stale_id in reporter._attempted_notices

        # A readiness swears in a fresh backend while the answer waits,
        # and the queue's bound evicts the notice mid-delivery: the
        # eviction resolves the notice on the record and leaves its marks
        # to the delivery, and nothing will ever deliver the notice again.
        reporter.ready_to_deliver()
        for index in range(3):
            response = await client.get(
                "/", headers={"Host": f"roll{index}.example.com"}
            )
            assert response.status == 421
        assert reporter._in_flight_evicted
        assert "stale.example.com" not in reporter._pending

        # The held answer arrives from the generation the readiness
        # swapped out, and the requeue that takes it resolves the
        # delivery: the identities the evicted notice held leave with it,
        # so the ones this console tracks are the ones the queue holds.
        gate["hold"].set()
        for _ in range(600):
            if reporter._in_flight is None:
                break
            await asyncio.sleep(0.01)
        assert reporter._in_flight is None
        assert stale_id not in reporter._attempted_notices
        assert stale_id not in reporter._accounted_notices
        assert reporter._attempted_notices <= set(reporter._pending_ids.values())
        assert reporter._accounted_notices <= set(reporter._pending_ids.values())

        # The second shape: a live backend acknowledges a delivery whose
        # notice the queue evicted while a fresh refusal of the same
        # hostname queued its own notice under the name. The first
        # exchange of the fresh refusal's notice fails and names it, and
        # the retry is taken while the queue rolls the notice out, its
        # answer held again behind a gate of its own.
        gate["hold"] = asyncio.Event()
        clock[0] = 10
        response = await client.get("/", headers={"Host": "fresh.example.com"})
        assert response.status == 421
        fresh_id = reporter._pending_ids["fresh.example.com"]
        for _ in range(6000):
            if (
                any(form.get("host") == "fresh.example.com" for form in delivered)
                and reporter._in_flight is None
            ):
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert fresh_id in reporter._accounted_notices
        for _ in range(6000):
            if reporter._in_flight == "fresh.example.com":
                break
            clock[0] += 0.06
            await asyncio.sleep(0.01)
        assert reporter._in_flight == "fresh.example.com"
        assert fresh_id in reporter._attempted_notices

        # The queue's bound evicts the notice mid-delivery, and a fresh
        # refusal of the same hostname queues its own notice under the
        # name: the live backend's answer for the evicted notice resolves
        # the delivery and the identities it held with it.
        for index in range(3):
            response = await client.get(
                "/", headers={"Host": f"push{index}.example.com"}
            )
            assert response.status == 421
        assert reporter._in_flight_evicted
        response = await client.get("/", headers={"Host": "fresh.example.com"})
        assert response.status == 421
        assert reporter._pending_ids["fresh.example.com"] != fresh_id
        gate["hold"].set()
        for _ in range(600):
            if reporter._in_flight is None:
                break
            await asyncio.sleep(0.01)
        assert reporter._in_flight is None
        assert fresh_id not in reporter._attempted_notices
        assert fresh_id not in reporter._accounted_notices
        assert reporter._attempted_notices <= set(reporter._pending_ids.values())
        assert reporter._accounted_notices <= set(reporter._pending_ids.values())
    finally:
        await client.close()
        await holding_backend.close()


@pytest.mark.asyncio
async def test_a_quiet_restart_pays_the_debt_it_recovered_with_no_refusal_to_carry_it(
    tmp_path, monkeypatch, root_log, caplog
):
    """The console that replaces a lost one reads the unpaid ownership
    the record holds back at its start, and the debt's payment used to
    wait for a refused request to schedule it: the delivery worker is the
    only timer that pays a due summary while the backend answers, so a
    startup that recovered a debt and a readiness that followed left the
    debt with no worker and no payer, and a quiet install held a paid
    window's counts owed forever. The worker starts the moment the debt
    is recovered now, with no refusal to arrive and no readiness to wait
    for: its paced look pays the debt once the hour it counts has run,
    however quiet the traffic stays."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(
        host_allowlist, "start_summary_flushes", lambda *args, **kwargs: False
    )
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend spends its hour's cap while it answers, the one past
        # the cap is held back into the backend's own window, and the
        # acknowledgement mirrors it back to the console.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR + 1):
            clock[0] = index
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        await settle()
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 1
        mirrored = reporter.mirrored_summary()
        assert mirrored is not None
        assert mirrored[2] == held[2]

        # A repeat of a hostname the backend acknowledged opens the
        # console's own overlapping window, and the console takes the
        # claim on the mirror's identities before either hour runs: the
        # entries the claim writes hold the window's facts beside the
        # decision, an ownership the payment has not completed.
        clock[0] = 25
        response = await client.get("/", headers={"Host": "up0.example.com"})
        assert response.status == 421
        own = reporter._lines.hour_suppressed_window()
        assert own is not None
        assert own[0] == 1
        assert reporter.pending_reports() == []
        for _ in range(200):
            if supervisor.host_policy.completed_windows_record_has(held[2]):
                break
            await asyncio.sleep(0.01)
        assert supervisor.host_policy.completed_windows_record_has(held[2])

        # The supervisor restarts before the payment, and the restarted
        # console recovers the debt with nothing else in hand: no request
        # is refused after the restart and no one calls the summary
        # printer by hand. The worker the recovery starts pays the debt
        # on its own paced look, once the hour it counts has run.
        await reporter.stop_drain()
        restarted = supervisor._RefusalReporter(
            "/_supervisor/host_refusal", now=lambda: clock[0]
        )
        assert restarted._recovered is not None
        assert restarted.pending_reports() == []
        clock[0] = 3640
        for _ in range(300):
            if any(line.startswith("Suppressed") for line in lines):
                break
            await asyncio.sleep(0.01)
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert len(console_summaries) == 1
        assert console_summaries[0].startswith(
            "Suppressed 1 host-refusal lines between "
        )
        assert restarted._recovered is None
        record = json.loads(
            Path(supervisor.host_policy.completed_windows_record_path()).read_text()
        )
        assert isinstance(record[held[2]], (int, float))
    finally:
        await client.close()
        await answering_backend.close()


@pytest.mark.asyncio
async def test_an_unrelated_payment_leaves_a_waiting_ownership_its_debt_to_pay(
    tmp_path, monkeypatch, root_log, caplog
):
    """A claim a console takes on a mirrored window's identities is a
    promise the payment has not completed, and the record used to age the
    promise out on the same span a completed proof keeps: an unrelated
    window's payment landing on the record past the span erased a
    waiting ownership with its update, and the debt a restart would have
    recovered was gone with it, its counts named nowhere ever. The
    ownership is held past every span now, until the payment completes
    it or a release returns it, and the record's updates renew the file
    around it: an unrelated payment merges in and the waiting claim
    keeps its place, so the console that replaces a lost one reads the
    debt back and pays it however late the pair's other traffic ran."""
    from app import host_allowlist

    monkeypatch.setattr(supervisor, "RETRY_PACE_SECONDS", 0.05)
    monkeypatch.setattr(supervisor, "MIN_RETRY_WAIT_SECONDS", 0.05)
    monkeypatch.setenv("BAZARR_SUPERVISOR_TOKEN", "the-supervisor-token")
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(
        host_allowlist, "start_summary_flushes", lambda *args, **kwargs: False
    )
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    caplog.set_level(logging.INFO)

    clock = [0]
    recorder = host_allowlist.BoundedRefusalRecorder(now=lambda: clock[0])
    monkeypatch.setattr(host_allowlist, "_refusals", recorder)
    config = _config()
    delivered = []
    backend_app = Flask(__name__)

    def deliver(form):
        """The backend's own notice route, over the form the report carried."""
        with backend_app.test_request_context(
            "/_supervisor/host_refusal",
            method="POST",
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token"},
            data=form,
        ):
            return host_allowlist.front_refusal_notice(config=config)

    async def notice(request):
        form = dict(await request.post())
        delivered.append(form)
        _body, _status, headers = deliver(form)
        if _status != 204:
            return web.Response(status=503)
        return web.Response(
            status=204,
            headers={supervisor.TOKEN_HEADER: "the-supervisor-token", **headers},
        )

    backend = web.Application()
    backend.router.add_route("POST", "/_supervisor/host_refusal", notice)
    answering_backend = TestClient(TestServer(backend))
    await answering_backend.start_server()
    client = await _supervisor_client(tmp_path, monkeypatch)
    try:
        reporter = supervisor._active_reporter
        monkeypatch.setattr(reporter, "_now", lambda: clock[0])
        monkeypatch.setattr(reporter._lines, "_now", lambda: clock[0])

        async def settle():
            for _ in range(6000):
                if not reporter.pending_reports():
                    return
                clock[0] += 0.06
                await asyncio.sleep(0.01)
            raise AssertionError("the reports never drained")

        # The backend spends its hour's cap while it answers, the one past
        # the cap is held back into the backend's own window, and the
        # acknowledgement mirrors it back to the console.
        monkeypatch.setattr(supervisor, "BACKEND_PORT", answering_backend.server.port)
        monkeypatch.setattr(supervisor, "BACKEND_TOKEN", "the-supervisor-token")
        for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR + 1):
            clock[0] = index
            response = await client.get("/", headers={"Host": f"up{index}.example.com"})
            assert response.status == 421
        await settle()
        held = recorder.hour_suppressed_window()
        assert held is not None
        assert held[0] == 1
        mirrored = reporter.mirrored_summary()
        assert mirrored is not None
        assert mirrored[2] == held[2]

        # A repeat of a hostname the backend acknowledged opens the
        # console's own overlapping window, and the console takes the
        # claim on the mirror's identities before either hour runs: the
        # entries the claim writes hold the window's facts beside the
        # decision, an ownership the payment has not completed.
        clock[0] = 25
        response = await client.get("/", headers={"Host": "up0.example.com"})
        assert response.status == 421
        own = reporter._lines.hour_suppressed_window()
        assert own is not None
        assert own[0] == 1
        assert reporter.pending_reports() == []
        for _ in range(200):
            if supervisor.host_policy.completed_windows_record_has(held[2]):
                break
            await asyncio.sleep(0.01)
        assert supervisor.host_policy.completed_windows_record_has(held[2])

        # An unrelated window's payment lands on the shared record long
        # after the claim was taken, past the span the record used to age
        # an unpaid ownership out on: the write renews the file around the
        # standing claim, and the debt it holds keeps its place through it.
        supervisor.host_policy.record_completed_windows(["unrelated-window-id"], 7401.0)
        assert supervisor.host_policy.completed_windows_record_has(
            "unrelated-window-id"
        )
        assert supervisor.host_policy.pending_window_ownerships()

        # The supervisor restarts before the payment: the fresh console
        # reads the debt back on its first look and pays the one summary
        # the mirror's counts owe once the hour they count has run,
        # completing the identities the claim holds with the payment.
        await reporter.stop_drain()
        restarted = supervisor._RefusalReporter(
            "/_supervisor/host_refusal", now=lambda: clock[0]
        )
        assert restarted._recovered is not None
        clock[0] = 7402
        supervisor._print_due_refusal_summary(restarted)
        console_summaries = [line for line in lines if line.startswith("Suppressed")]
        assert len(console_summaries) == 1
        assert console_summaries[0].startswith(
            "Suppressed 1 host-refusal lines between "
        )
        assert restarted._recovered is None
        record = json.loads(
            Path(supervisor.host_policy.completed_windows_record_path()).read_text()
        )
        assert isinstance(record[held[2]], (int, float))

        # The backend's own flush meets the payment the restarted console
        # logged and drops the copy it holds, logging nothing beside the
        # one line the pair owes the mirror's counts.
        host_allowlist._flush_suppressed_summary()
        backend_summaries = [
            message
            for message in root_log.messages
            if "host-refusal log lines" in message
        ]
        assert backend_summaries == []
        assert recorder.hour_suppressed_window() is None
    finally:
        await client.close()
        await answering_backend.close()


def test_a_stalled_capture_resumes_inside_the_newer_reservations_hour(
    tmp_path, monkeypatch
):
    """A payment timer captures its moment before it waits on the
    record's lock, and a pause that holds the lock past an hour lets the
    other process pay a summary in the meantime: the stalled timer's
    stale capture then read the newer reservation as further ahead than
    the hour and the hour as open, so the pair named two adjacent lines
    the one summary an hour does not allow. The reservation captures its
    moment under the lock now, after the waits, from the clock the caller
    passes, and the same locked capture is the moment the reservation
    records and the stamp the payment carries: a timer that resumed past
    another line asks inside the hour that line opened, holds its counts
    and pays once the hour has run, so the two lines stay an hour apart
    however long the lock held the first one behind it."""
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))

    # The stalled timer's own window opened an hour and more before the
    # capture it is about to take: the cap is spent and one held-back
    # refusal counts into the window, due at the moment the timer wakes.
    moments = {"now": -3520.0}
    recorder = supervisor.host_policy.BoundedRefusalRecorder(now=lambda: moments["now"])
    for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR):
        assert recorder.note(f"early{index}.example.com") is True
    assert recorder.note("held.example.com") is False
    window = recorder.hour_suppressed_window()
    assert window is not None
    assert window[0] == 1

    # The other layer's timer pays while this one is stalled behind the
    # record's lock: its line lands an hour and one moment past the
    # stalled timer's capture, and the reservation records it.
    assert supervisor.host_policy.reserve_summary_emission(3701.0)

    # The stalled timer wakes with the capture it took before the wait,
    # and the lock's wait has run past the hour: the reservation captures
    # its own moment under the lock, inside the hour the newer line
    # opened, and the payment meets the reservation and holds its counts.
    stall = [100.0, 3735.0]

    def stalled_clock():
        if stall:
            return stall.pop(0)
        return moments["now"]

    monkeypatch.setattr(recorder, "_now", stalled_clock)
    assert recorder.take_summary() is None
    assert recorder.hour_suppressed_window() is not None

    # The stalled timer pays once the hour since the pair's last line has
    # run, and the payment carries the moment the reservation captured
    # under the lock, the second line an hour after the first.
    moments["now"] = 7302.0
    summary = recorder.take_summary()
    assert summary is not None
    assert summary[2] == 7302.0
    assert recorder.hour_suppressed_window() is None


def test_lost_acknowledgements_hold_the_pairs_line_cap_to_one_budget(
    tmp_path, monkeypatch
):
    """The pair's line cap is one budget the two processes share, and the
    layers' own in-memory allowances used to consult it separately: a
    backend that named twenty refusals in lines of its own and lost every
    answer to them left the console's budget as empty as it began, and
    twenty more failures no backend ever processed drew twenty more lines
    from the fallback, forty in the hour the cap holds at twenty. The
    per-host and the total line allowances are reserved in the shared
    state under the record's lock before either process logs now, so the
    one budget bounds both layers' lines together: a refused reservation
    suppresses the line the way the hour's own cap does, and the
    fallback's refusals count into the console's window as held-back
    lines while the backend's lines stand for the rest of the hour."""
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    lines = []
    monkeypatch.setattr(supervisor, "_print_refusal_line", lines.append)
    clock = [0]
    backend = supervisor.host_policy.BoundedRefusalRecorder(now=lambda: clock[0])
    reporter = supervisor._RefusalReporter(
        "/_supervisor/host_refusal", now=lambda: clock[0]
    )
    cap = supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR

    # Twenty backend-accounted notices whose acknowledgements were lost:
    # the backend names each refusal in a line of its own, and the console
    # never hears an answer that would fold the lines into its budget.
    for index in range(cap):
        assert backend.note(f"lost{index}.example.com") is True

    # Twenty distinct failures before any backend processing: the reports
    # reached no backend, so the console's fallback is the only layer
    # that can name the refusals, and the pair's one shared cap bounds the
    # lines the two layers write together.
    for index in range(cap):
        host = f"unreached{index}.example.com"
        assert reporter.report_due(host) is True
        reporter.report_failed(host)

    # The pair's hour holds the backend's cap of lines and no more: the
    # fallback's refusals count into the console's window as held-back
    # lines, the way every other refusal the shared cap holds back does.
    assert len(lines) == 0
    window = reporter._lines.hour_suppressed_window()
    assert window is not None
    assert window[0] == cap


def test_a_stalled_line_reservation_resumes_inside_the_newer_budgets_hour(
    tmp_path, monkeypatch
):
    """A line reservation waits for the record's lock on the moment its
    caller captured, and a pause that holds the lock past an hour lets
    the other process spend the pair's whole line budget in the
    meantime: the stalled caller's stale capture then pruned the newer
    stamps away as clocks the pair does not share and granted a line
    over the budget they held, so the pair lost its one cap to a line an
    hour behind the ones that spent it. The reservation captures its own
    moment under the lock now, after the wait, from the clock the caller
    passes, and the pair's budget decides on the moment the lock gives:
    a caller that resumes past the newer lines' hour meets their stamps,
    is refused and counts its held-back line into the window at the
    moment the wait has run to, the budget the newer lines spent still
    binding the next caller inside it, and once the hour has run the
    reservation grants again and the line's accounting carries the
    granted stamp, the hostname's pace and the hour's line times
    alike."""
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))

    # The other layer spent the pair's whole line cap while this caller
    # waited to be told: twenty lines stamped inside one hour of each
    # other, on the record the pair shares.
    for index in range(supervisor.host_policy.REFUSAL_LOG_LINES_PER_HOUR):
        assert supervisor.host_policy.reserve_refusal_line(
            f"other{index}.example.com", 3701.0 + index
        )

    # The stalled caller arrives with a capture an hour behind the
    # record's lock, and the wait runs past the hour: the reservation
    # captures its own moment under the lock, meets the newer stamps,
    # refuses, and the line is held back and counted into the window at
    # the moment the wait has run to.
    moments = {"now": 3735.0}
    stall = [100.0, 3735.0]

    def stalled_clock():
        if stall:
            return stall.pop(0)
        return moments["now"]

    recorder = supervisor.host_policy.BoundedRefusalRecorder(now=stalled_clock)
    assert recorder.note("stalled.example.com") is False
    held = recorder.hour_suppressed_window()
    assert held is not None
    assert held[0] == 1
    assert held[1] == 3735.0
    assert recorder.hour_line_times() == []

    # The pair's one budget holds: a fresh caller inside the same hour
    # meets the twenty lines the other layer spent and is held back the
    # same way, because the stalled caller's refusal overwrote nothing.
    assert (
        supervisor.host_policy.reserve_refusal_line("fresh.example.com", 3736.0) is None
    )

    # Once the hour since the pair's newest line has run, a caller
    # stalled behind the lock again is granted on the moment the lock
    # gives, past the newer stamps' hour, and the granted stamp is what
    # the line accounting carries: the hour's line times and the
    # hostname's pace both hold the locked capture, and not the stale
    # one the wait began with.
    moments["now"] = 7400.0
    stall.extend([7300.0, 7400.0])
    assert recorder.note("granted.example.com") is True
    assert recorder.hour_line_times() == [7400.0]
    assert recorder.hour_line_hosts() == [("granted.example.com", 7400.0)]


def test_a_supervisor_restart_resolves_the_notices_a_lost_one_left_unresolved(
    tmp_path, monkeypatch
):
    """A console that is lost takes its pending queue with it, and the
    notices it held are owed no acknowledgement and no eviction ever:
    their outcomes stand unresolved on the record the pair shares
    across restarts, one per refusal the lost console ever reported,
    and every later update rewrites the file that holds them all, so
    the record grows without bound however long the pair runs. The
    console that replaces a lost one can answer for the notices it can
    see alone, the ones its own queue holds and the one an in-flight
    delivery carries, and its startup reconciles the rest under the
    lock: the abandoned outcomes are resolved into the bounded
    tombstones the record already keeps, a late write for an abandoned
    notice meets its resolution and lands nothing, and a notice the
    new queue holds keeps its facts for its own delivery to
    resolve."""
    monkeypatch.setenv("BAZARR_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(supervisor.host_policy, "REFUSED_HOSTS_LIMIT", 3)
    monkeypatch.setattr(supervisor, "BACKEND_PORT", 6767)

    def read_the_notice_record():
        path = Path(supervisor.host_policy.notice_receipts_record_path())
        if not path.exists():
            return {}
        return json.loads(path.read_text())

    # The lost console's notices: outcomes their deliveries never
    # resolved, standing on the record a year past their refusals with
    # no queue left to hold them.
    lost_ids = []
    for index in range(5):
        notice_id = supervisor.host_policy.mint_notice_id()
        assert supervisor.host_policy.record_notice_accounted(
            notice_id, time.time() - 365 * 86400
        )
        lost_ids.append(notice_id)
    record = read_the_notice_record()
    assert len(record) == 5
    assert all("resolved" not in entry for entry in record.values())

    # The console that replaces the lost one starts with an empty
    # queue, and its startup reconciles the abandoned outcomes under
    # the lock: the entries no live holder keeps are resolved into the
    # bounded tombstones, and the record is bounded again.
    restarted = supervisor._RefusalReporter("/_supervisor/host_refusal")
    record = read_the_notice_record()
    assert len(record) <= supervisor.host_policy.REFUSED_HOSTS_LIMIT
    assert all(
        isinstance(entry.get("resolved"), (int, float)) for entry in record.values()
    )

    # A late write for an abandoned notice meets its tombstone and
    # lands nothing, whichever fact it carries, and the naming the
    # outcome assigned survives the resolution the way the console's
    # own trim keeps it.
    late_id = lost_ids[-1]
    assert late_id in record
    assert supervisor.host_policy.record_notice_accounted(late_id, time.time()) is False
    supervisor.host_policy.record_notice_receipt(late_id, time.time())
    entry = read_the_notice_record()[late_id]
    assert isinstance(entry.get("resolved"), (int, float))
    assert "received" not in entry
    assert isinstance(entry.get("accounted"), (int, float))

    # A notice the new queue holds is untouched: its facts are its own
    # delivery's, and the same reconciliation reads the record again
    # without resolving what a live holder still carries.
    assert restarted.report_due("live.example.com") is True
    live_id = restarted._pending_ids["live.example.com"]
    assert supervisor.host_policy.record_notice_accounted(live_id, time.time())
    restarted._resolve_abandoned_notices()
    entry = read_the_notice_record()[live_id]
    assert "resolved" not in entry
    assert isinstance(entry.get("accounted"), (int, float))
