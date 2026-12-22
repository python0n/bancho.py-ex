"""Keys of our own programs, used by both versions of the api."""

from __future__ import annotations

import secrets

from fastapi import Header

import app.settings


def sees_cheats(
    x_lazer_key: str | None = Header(None, include_in_schema=False),
) -> bool:
    """Only the lazer gateway and the Discord bot know the rankings for plays with cheats."""
    key = app.settings.LAZER_API_KEY
    return (
        bool(key)
        and x_lazer_key is not None
        and secrets.compare_digest(x_lazer_key.encode(), key.encode())
    )
