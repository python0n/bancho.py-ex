from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

import app.state.services
from app.objects.beatmap import api_get_beatmaps


@pytest.mark.parametrize(
    ("code", "body", "expected"),
    [
        (200, b'[{"beatmap_id": "1"}]', {"data": [{"beatmap_id": "1"}], "status_code": 200}),
        (200, b"[]", {"data": None, "status_code": 200}),
        # not an answer about maps: must not look like a map that is gone
        (200, b"<html>busy</html>", {"data": None, "status_code": 502}),
        (200, b"", {"data": None, "status_code": 502}),
        (404, b"<html></html>", {"data": None, "status_code": 502}),
        (200, b'{"error": "busy"}', {"data": None, "status_code": 502}),
    ],
)
async def test_answer_of_the_osu_api(
    monkeypatch: pytest.MonkeyPatch, code: int, body: bytes, expected: dict[str, object],
) -> None:
    async def get(url: str, params: dict[str, object]) -> httpx.Response:
        return httpx.Response(code, content=body)

    monkeypatch.setattr(app.state.services, "http_client", SimpleNamespace(get=get), raising=False)
    assert await api_get_beatmaps(b=1) == expected
