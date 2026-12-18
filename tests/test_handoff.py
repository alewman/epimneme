# SPDX-License-Identifier: MIT
"""File hand-offs: SigV4 presigning, request checks, and the REST endpoints.

The presigner is checked against botocore's when botocore is installed (dev
extra). Live behaviour against the store was checked by hand on 2026-12-18.
"""

from __future__ import annotations

import datetime as dt
import urllib.parse
from unittest.mock import patch

import pytest

from epimneme import handoff
from epimneme.handoff import HandoffConfig, HandoffError

CFG = HandoffConfig(
    public_url="https://s3.example.test",
    internal_url="http://garage:3900",
    region="us-east-1",
    access_key_id="GKTESTKEYID",
    secret_access_key="testsecret",
    key_buckets={"test-agent": "handoff-test", "test-admin": "handoff-test"},
    max_bytes=1000,
)
NOW = dt.datetime(2026, 12, 18, 22, 0, 0, tzinfo=dt.timezone.utc)


# ── Presigning ───────────────────────────────────────────────────────────────


def _botocore_url(method: str, key: str, query: dict | None = None) -> str:
    botocore = pytest.importorskip("botocore")
    from botocore.auth import S3SigV4QueryAuth
    from botocore.awsrequest import AWSRequest
    from botocore.credentials import Credentials

    url = f"{CFG.public_url}/handoff-test" + (f"/{urllib.parse.quote(key, safe='-_.~/')}" if key else "")
    if query:
        url += "?" + urllib.parse.urlencode(query, quote_via=urllib.parse.quote)
    req = AWSRequest(method=method, url=url)
    auth = S3SigV4QueryAuth(Credentials(CFG.access_key_id, CFG.secret_access_key),
                            "s3", CFG.region, expires=900)
    auth.add_auth(req)
    assert botocore  # imported for the skip
    return req.url


def _signed_at(url: str) -> dt.datetime:
    """The time botocore signed with, so ours can sign at the same instant."""
    return dt.datetime.strptime(_params(url)["X-Amz-Date"], "%Y%m%dT%H%M%SZ").replace(
        tzinfo=dt.timezone.utc)


def _params(url: str) -> dict:
    return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))


@pytest.mark.parametrize("key", ["proj/reports/sr032.sql", "emu/bundles/a-b_c.v1.bundle"])
def test_get_signature_matches_botocore(key):
    theirs = _botocore_url("GET", key)
    ours = handoff.presign(method="GET", base_url=CFG.public_url, bucket="handoff-test", key=key,
                           access_key_id=CFG.access_key_id, secret_access_key=CFG.secret_access_key,
                           region=CFG.region, expires=900, now=_signed_at(theirs))
    assert _params(ours)["X-Amz-Signature"] == _params(theirs)["X-Amz-Signature"]
    assert urllib.parse.urlsplit(ours).path == urllib.parse.urlsplit(theirs).path


def test_list_signature_matches_botocore():
    q = {"list-type": "2", "prefix": "proj/reports/", "max-keys": "200"}
    theirs = _botocore_url("GET", "", q)
    ours = handoff.presign(method="GET", base_url=CFG.public_url, bucket="handoff-test", key="",
                           access_key_id=CFG.access_key_id, secret_access_key=CFG.secret_access_key,
                           region=CFG.region, expires=900, now=_signed_at(theirs), query=q)
    assert _params(ours)["X-Amz-Signature"] == _params(theirs)["X-Amz-Signature"]


def test_put_signs_content_length():
    out = handoff.make_url(CFG, key_name="test-agent", project="proj", path="a.txt",
                           method="PUT", content_length=12, now=NOW)
    p = _params(out["url"])
    assert p["X-Amz-SignedHeaders"] == "content-length;host"
    assert out["headers"] == {"Content-Length": "12"}
    assert out["url"].startswith("https://s3.example.test/handoff-test/proj/a.txt?")
    assert out["tag"] == "file:handoff-test/proj/a.txt"
    assert out["expires_at"] == (NOW + dt.timedelta(seconds=900)).isoformat()


# ── Request checks ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("path", [
    "", "a.txt\n", "/abs", "a//b", "a/../b", "./a", "a/", "sp ace", "semi;colon", "x" * 513, "ü.txt",
])
def test_bad_paths_refused(path):
    with pytest.raises(HandoffError):
        handoff.check_path(path)


@pytest.mark.parametrize("path", ["a.txt", "reports/2026-12/sr032.sql", "bundle_v1.tar.gz"])
def test_good_paths_accepted(path):
    assert handoff.check_path(path) == path


def _status(**kw):
    args = dict(key_name="test-agent", project="proj", path="a.txt", method="GET")
    args.update(kw)
    cfg = args.pop("cfg", CFG)
    with pytest.raises(HandoffError) as e:
        handoff.make_url(cfg, **args)
    return e.value.status


def test_request_refusals():
    assert _status(cfg=HandoffConfig()) == 503                   # not configured
    assert _status(key_name="other-key") == 403                  # no bucket for key
    assert _status(method="DELETE") == 400
    assert _status(method="PUT") == 400                          # no content_length
    assert _status(method="PUT", content_length=1001) == 413     # over max_bytes
    assert _status(sha256="ABC") == 400
    assert _status(expires_in=30) == 400
    assert _status(expires_in=7200) == 400
    assert _status(project="a/b") == 400


def test_config_from_env(monkeypatch):
    monkeypatch.setenv("EPIMNEME_HANDOFF_PUBLIC_URL", "https://s3.example.test/")
    monkeypatch.setenv("EPIMNEME_HANDOFF_ACCESS_KEY_ID", "id")
    monkeypatch.setenv("EPIMNEME_HANDOFF_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setenv("EPIMNEME_HANDOFF_KEY_BUCKETS", '{"a": "handoff-a"}')
    cfg = HandoffConfig.from_env()
    assert cfg.enabled
    assert cfg.public_url == "https://s3.example.test"
    assert cfg.internal_url == "https://s3.example.test"
    assert cfg.key_buckets == {"a": "handoff-a"}
    monkeypatch.setenv("EPIMNEME_HANDOFF_KEY_BUCKETS", "not json")
    assert HandoffConfig.from_env().key_buckets == {}


def test_list_parses_store_answer():
    xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
  <Name>handoff-test</Name><Prefix>proj/</Prefix><IsTruncated>false</IsTruncated>
  <Contents><Key>proj/reports/a.sql</Key><LastModified>2026-12-18T22:00:00.000Z</LastModified>
    <ETag>"abc"</ETag><Size>42</Size></Contents>
</ListBucketResult>"""

    class _Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return xml

    with patch("epimneme.handoff.urllib.request.urlopen", return_value=_Resp()) as op:
        out = handoff.list_files(CFG, key_name="test-agent", project="proj")
    assert op.call_args.args[0].startswith("http://garage:3900/handoff-test?")
    assert out["files"] == [{"path": "reports/a.sql", "key": "proj/reports/a.sql", "size": 42,
                             "last_modified": "2026-12-18T22:00:00.000Z", "etag": "abc"}]
    assert out["truncated"] is False


# ── REST ─────────────────────────────────────────────────────────────────────


@pytest.fixture
def handoff_cfg(mock_store):
    from epimneme.core.models import Project
    mock_store.get_project.side_effect = lambda name: Project(name=name) if name != "gone" else None
    with patch("epimneme.handoff._config", CFG):
        yield CFG


class TestHandoffEndpoints:
    @pytest.mark.asyncio
    async def test_put_url(self, async_client, handoff_cfg):
        resp = await async_client.post("/api/handoff/url", json={
            "project": "proj", "path": "a.txt", "method": "PUT", "content_length": 10,
            "sha256": "0" * 64})
        # async_client authenticates as test-admin
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["key"] == "proj/a.txt"
        assert body["sha256_tag"] == "sha256:" + "0" * 64

    @pytest.mark.asyncio
    async def test_error_status_passes_through(self, async_client, handoff_cfg):
        resp = await async_client.post("/api/handoff/url", json={
            "project": "proj", "path": "../x", "method": "GET"})
        assert resp.status_code == 400

    @pytest.mark.asyncio
    async def test_scoped_key_cannot_reach_other_project(self, async_client, handoff_cfg, agent_auth):
        from epimneme.auth import get_auth
        from epimneme.server import app
        agent_auth.name = "test-agent"
        app.dependency_overrides[get_auth] = lambda: agent_auth
        ok = await async_client.post("/api/handoff/url", json={
            "project": "proj-a", "path": "a.txt", "method": "GET"})
        denied = await async_client.post("/api/handoff/url", json={
            "project": "proj-b", "path": "a.txt", "method": "GET"})
        listing = await async_client.get("/api/handoff/files", params={"project": "proj-b"})
        assert ok.status_code == 200
        assert denied.status_code == 403
        assert listing.status_code == 403


class TestHandoffNeedsAProject:
    @pytest.mark.asyncio
    async def test_unknown_project_is_404(self, async_client, handoff_cfg):
        url = await async_client.post("/api/handoff/url", json={
            "project": "gone", "path": "a.txt", "method": "GET"})
        files = await async_client.get("/api/handoff/files", params={"project": "gone"})
        assert url.status_code == 404
        assert files.status_code == 404
