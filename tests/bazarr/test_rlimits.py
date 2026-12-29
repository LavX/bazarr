# coding=utf-8

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest


def _load_supervisor():
    path = Path(__file__).resolve().parents[2] / "docker" / "supervisor.py"
    spec = importlib.util.spec_from_file_location("test_supervisor_rlimits", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fake_resource(soft, hard, *, max_accepted=None, fail_exc=None, rlim_infinity=-1):
    state = {"limit": (soft, hard), "calls": []}

    def getrlimit(which):
        assert which == 7
        return state["limit"]

    def setrlimit(which, value):
        state["calls"].append((which, value))
        if fail_exc is not None:
            raise fail_exc
        if max_accepted is not None and value[0] > max_accepted:
            raise ValueError("not allowed to raise maximum limit")
        state["limit"] = value

    return SimpleNamespace(
        RLIMIT_NOFILE=7,
        RLIM_INFINITY=rlim_infinity,
        getrlimit=getrlimit,
        setrlimit=setrlimit,
    ), state


@pytest.mark.parametrize("use_supervisor", [False, True])
def test_raise_open_file_limit_lifts_1024_soft_to_capped_target(
    monkeypatch, use_supervisor
):
    fake_res, state = _fake_resource(1024, 524288)
    monkeypatch.setitem(__import__("sys").modules, "resource", fake_res)

    if use_supervisor:
        fn = _load_supervisor()._raise_open_file_limit
    else:
        from utilities.rlimits import raise_open_file_limit as fn

    result = fn(65536)
    assert result == (65536, 524288)
    assert state["calls"] == [(7, (65536, 524288))]


def test_raise_open_file_limit_respects_lower_hard_ceiling(monkeypatch):
    from utilities.rlimits import raise_open_file_limit

    fake_res, state = _fake_resource(1024, 4096)
    monkeypatch.setitem(__import__("sys").modules, "resource", fake_res)

    assert raise_open_file_limit(65536) == (4096, 4096)
    assert state["calls"] == [(7, (4096, 4096))]


def test_raise_open_file_limit_does_not_lower_already_high_soft_limit(monkeypatch):
    from utilities.rlimits import raise_open_file_limit

    fake_res, state = _fake_resource(131072, 524288)
    monkeypatch.setitem(__import__("sys").modules, "resource", fake_res)

    assert raise_open_file_limit(65536) == (131072, 524288)
    assert state["calls"] == []


@pytest.mark.parametrize("use_supervisor", [False, True])
def test_raise_open_file_limit_steps_down_on_macos_infinity_cap(
    monkeypatch, use_supervisor
):
    macos_inf = 0x7FFFFFFFFFFFFFFF
    fake_res, state = _fake_resource(
        256, macos_inf, max_accepted=10240, rlim_infinity=macos_inf
    )
    monkeypatch.setitem(__import__("sys").modules, "resource", fake_res)

    if use_supervisor:
        fn = _load_supervisor()._raise_open_file_limit
    else:
        from utilities.rlimits import raise_open_file_limit as fn

    assert fn(65536) == (10240, macos_inf)
    assert [c[1][0] for c in state["calls"]] == [65536, 16384, 10240]


@pytest.mark.parametrize(
    "exc",
    [OSError("operation not permitted"), ValueError("invalid limit")],
)
def test_raise_open_file_limit_handles_setrlimit_errors(monkeypatch, exc):
    from utilities.rlimits import raise_open_file_limit

    fake_res, _ = _fake_resource(1024, 524288, fail_exc=exc)
    monkeypatch.setitem(__import__("sys").modules, "resource", fake_res)
    assert raise_open_file_limit(65536) is None


def test_waitress_server_options_enables_poll_when_supported(monkeypatch):
    import select
    from app.app import waitress_server_options

    if hasattr(select, "poll"):
        assert waitress_server_options().get("asyncore_use_poll") is True

    monkeypatch.delattr(select, "poll", raising=False)
    assert "asyncore_use_poll" not in waitress_server_options()
