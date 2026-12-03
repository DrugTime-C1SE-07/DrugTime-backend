"""Unit tests for DAV catalog HTTP pagination fetcher (T5, AC1)."""

from __future__ import annotations

import json

import httpx
import pytest

from drugtime.modules.catalog.fetchers import fetch_dav_drugbank_pages


def _make_response(
    items: list[dict[str, object]], total_count: int | None, url: str = "https://dav.example/api"
) -> httpx.Response:
    body = {"result": {"items": items, "totalCount": total_count}}
    return httpx.Response(
        200,
        content=json.dumps(body).encode("utf-8"),
        request=httpx.Request("POST", url),
    )


def test_fetch_dav_drugbank_pages_uses_500_page_size_and_paginates_by_total_count(monkeypatch):
    calls: list[dict[str, object]] = []
    pages = [
        ([{"soDangKy": f"VD-{i}"} for i in range(500)], 1200),
        ([{"soDangKy": f"VD-{i}"} for i in range(500, 1000)], 1200),
        ([{"soDangKy": f"VD-{i}"} for i in range(1000, 1200)], 1200),
    ]

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            calls.append({"url": url, **json})
            items, total = pages[len(calls) - 1]
            return _make_response(items, total)

    monkeypatch.setattr(httpx, "Client", FakeClient)

    received = list(fetch_dav_drugbank_pages("https://dav.example/api"))

    assert len(received) == 3
    assert [c["skipCount"] for c in calls] == [0, 500, 1000]
    assert all(c["maxResultCount"] == 500 for c in calls)


def test_fetch_dav_drugbank_pages_stops_on_empty_items(monkeypatch):
    calls = 0

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def post(self, _url: str, *, json: dict[str, object]) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return _make_response([{"soDangKy": "VD-1"}], None)
            return _make_response([], None)

    monkeypatch.setattr(httpx, "Client", FakeClient)

    received = list(fetch_dav_drugbank_pages("https://dav.example/api"))

    assert len(received) == 2
    assert calls == 2


def test_fetch_dav_drugbank_pages_rejects_invalid_page_size_or_payload(monkeypatch):
    with pytest.raises(ValueError, match="page_size must be positive"):
        list(fetch_dav_drugbank_pages(page_size=0))

    class BadClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def post(self, url: str, *, json: dict[str, object]) -> httpx.Response:
            return httpx.Response(
                200,
                json={"result": {"items": "not-a-list", "totalCount": 1}},
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(httpx, "Client", BadClient)

    with pytest.raises(ValueError, match="result.items"):
        list(fetch_dav_drugbank_pages("https://dav.example/api"))
