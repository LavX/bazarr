# coding=utf-8
"""Completeness and fail-closed tests for Socket.IO event room routing."""

from __future__ import annotations

import ast
import logging
from pathlib import Path

from app.event_handler import ROOM_FOR_TYPE, room_for


def _collect_event_stream_literals() -> set[str]:
    bazarr_root = Path(__file__).resolve().parents[2] / "bazarr"
    literals: set[str] = set()
    for py_file in bazarr_root.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8", errors="ignore"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "event_stream"
            ):
                target = node.args[0] if node.args else None
                if target is None:
                    for kw in node.keywords:
                        if kw.arg == "type":
                            target = kw.value
                            break
                if isinstance(target, ast.Constant) and isinstance(target.value, str):
                    literals.add(target.value)
    return literals


def test_every_emitted_event_literal_is_classified_in_room_table():
    literals = _collect_event_stream_literals()
    assert len(literals) >= 20
    missing = sorted(literals - set(ROOM_FOR_TYPE))
    assert missing == [], f"Unclassified event_stream literals: {missing}"


def test_room_for_routes_known_and_unknown_types_safely(caplog):
    assert room_for("series") == "perm:library.read"
    assert room_for("movie") == "perm:library.read"
    assert room_for("jobs") == "perm:library.read"
    assert room_for("languages") == "perm:any"
    assert room_for("settings") == "perm:admin"
    assert room_for("task") == "perm:admin"
    assert room_for("backup") == "perm:admin"

    with caplog.at_level(logging.ERROR):
        assert room_for("nope") == "perm:admin"
    assert any("nope" in rec.message for rec in caplog.records)
