"""The foundryvtt/pf2e releases lookup authenticates when GITHUB_TOKEN is set.

Unauthenticated calls share a 60/hour per-IP limit that busy CI runners
exhaust, failing ingestion with "403 rate limit exceeded". The token must be
sent to the API call only, never to the asset download, and its absence must
leave the anonymous behaviour unchanged.

No test here touches the network: httpx is stubbed.
"""

from __future__ import annotations

import httpx
import pytest

from pf2e_mcp.ingestion import source

RELEASES = [
    {"tag_name": "sf2e-1.0.0", "assets": []},
    {
        "tag_name": "pf2e-7.1.0",
        "assets": [{"name": "json-assets.zip", "browser_download_url": "https://example.invalid/json-assets.zip"}],
    },
]


@pytest.fixture
def sent(monkeypatch):
    captured: dict = {}

    def fake_get(url, **kwargs):
        captured["url"] = url
        captured["headers"] = kwargs.get("headers") or {}
        return httpx.Response(200, json=RELEASES, request=httpx.Request("GET", url))

    monkeypatch.setattr(source.httpx, "get", fake_get)
    return captured


def test_sends_bearer_token_when_set(monkeypatch, sent):
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    release = source.get_latest_release()
    assert release.tag == "pf2e-7.1.0"
    assert sent["url"] == source.RELEASES_API
    assert sent["headers"]["Authorization"] == "Bearer test-token"


@pytest.mark.parametrize("value", [None, "", "   "])
def test_anonymous_without_token(monkeypatch, sent, value):
    if value is None:
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    else:
        monkeypatch.setenv("GITHUB_TOKEN", value)
    source.get_latest_release()
    assert "Authorization" not in sent["headers"]


def test_asset_download_never_carries_token(monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    seen: dict = {}

    class FakeStream:
        def __init__(self, method, url, **kwargs):
            seen["headers"] = kwargs.get("headers")

        def __enter__(self):
            raise RuntimeError("stop before writing")

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(source.httpx, "stream", FakeStream)
    with pytest.raises(RuntimeError, match="stop before writing"):
        source.download_and_extract(source.Release(tag="pf2e-7.1.0", asset_url="https://example.invalid/a.zip"), tmp_path)
    assert not seen["headers"]
