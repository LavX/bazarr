# coding=utf-8
"""Pure identity principal carried on authenticated requests."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Principal:
    user_id: int
    username: str
    role_slug: str
    permissions: frozenset[str]
    auth_epoch: int
    is_bootstrap: bool
    via: str  # "apikey" | "session" | "basic" | "implicit"
