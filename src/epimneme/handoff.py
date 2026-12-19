# SPDX-License-Identifier: MIT
"""File hand-offs between agents: presigned S3 URLs on the Garage store.

Epimneme never carries the bytes. An agent asks, with its normal key, for a
short-lived URL to PUT or GET ``<project>/<path>`` in its hand-off bucket;
the server checks the project against the key's grant and signs the URL. The
storage key lives only here (environment), so agents never hold it.

Signing is AWS Signature Version 4 in query-string form, written out with the
standard library (DOC: AWS "Authenticating Requests: Using Query Parameters").
tests/test_handoff.py checks it against botocore's presigner when that is
installed. The payload is UNSIGNED-PAYLOAD, as presigned URLs always are; a
PUT signs ``content-length`` so the uploader cannot exceed the declared size.

Settings (all EPIMNEME_HANDOFF_*):
  PUBLIC_URL        base the agents reach, e.g. https://s3.supertux.com
  INTERNAL_URL      base the server uses for its own calls (default PUBLIC_URL)
  REGION            S3 region the store expects (default us-east-1)
  ACCESS_KEY_ID / SECRET_ACCESS_KEY   the store key (read/write, not owner)
  KEY_BUCKETS       JSON object: Epimneme key name or key-group name -> bucket
                    (a key's own entry wins over its group's)
  MAX_BYTES         largest PUT (default 512 MiB)
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import json
import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Optional

_SAFE = "-_.~"
_PATH_RE = re.compile(r"^[A-Za-z0-9._\-/]+$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_EXPIRES = 3600
DEFAULT_EXPIRES = 900


class HandoffError(Exception):
    """A request the caller can fix; ``status`` is the HTTP status to return."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass
class HandoffConfig:
    public_url: str = ""
    internal_url: str = ""
    region: str = "us-east-1"
    access_key_id: str = ""
    secret_access_key: str = ""
    key_buckets: dict[str, str] = field(default_factory=dict)
    max_bytes: int = 512 * 1024 * 1024

    @property
    def enabled(self) -> bool:
        return bool(self.public_url and self.access_key_id and self.secret_access_key)

    @classmethod
    def from_env(cls) -> "HandoffConfig":
        e = os.environ
        public = e.get("EPIMNEME_HANDOFF_PUBLIC_URL", "").rstrip("/")
        try:
            buckets = json.loads(e.get("EPIMNEME_HANDOFF_KEY_BUCKETS", "") or "{}")
        except json.JSONDecodeError:
            buckets = {}
        return cls(
            public_url=public,
            internal_url=e.get("EPIMNEME_HANDOFF_INTERNAL_URL", "").rstrip("/") or public,
            region=e.get("EPIMNEME_HANDOFF_REGION", "us-east-1"),
            access_key_id=e.get("EPIMNEME_HANDOFF_ACCESS_KEY_ID", ""),
            secret_access_key=e.get("EPIMNEME_HANDOFF_SECRET_ACCESS_KEY", ""),
            key_buckets={str(k): str(v) for k, v in buckets.items()} if isinstance(buckets, dict) else {},
            max_bytes=int(e.get("EPIMNEME_HANDOFF_MAX_BYTES", str(512 * 1024 * 1024))),
        )


# ── SigV4 query-string presigning ────────────────────────────────────────────


def _q(s: str, safe: str = _SAFE) -> str:
    return urllib.parse.quote(s, safe=safe)


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def presign(
    *,
    method: str,
    base_url: str,
    bucket: str,
    key: str,
    access_key_id: str,
    secret_access_key: str,
    region: str,
    expires: int,
    now: Optional[_dt.datetime] = None,
    query: Optional[dict[str, str]] = None,
    headers: Optional[dict[str, str]] = None,
) -> str:
    """Return a path-style presigned URL (SigV4, query-string auth)."""
    parts = urllib.parse.urlsplit(base_url)
    host = parts.netloc
    now = (now or _dt.datetime.now(_dt.timezone.utc)).astimezone(_dt.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    day = now.strftime("%Y%m%d")
    scope = f"{day}/{region}/s3/aws4_request"

    signed = {"host": host}
    for k, v in (headers or {}).items():
        signed[k.lower()] = str(v).strip()
    signed_names = ";".join(sorted(signed))

    params = dict(query or {})
    params.update({
        "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
        "X-Amz-Credential": f"{access_key_id}/{scope}",
        "X-Amz-Date": amz_date,
        "X-Amz-Expires": str(expires),
        "X-Amz-SignedHeaders": signed_names,
    })
    canonical_query = "&".join(f"{_q(k)}={_q(v)}" for k, v in sorted(params.items()))
    path = parts.path.rstrip("/") + "/" + _q(bucket) + ("/" + _q(key, safe=_SAFE + "/") if key else "")
    canonical_headers = "".join(f"{k}:{signed[k]}\n" for k in sorted(signed))
    canonical_request = "\n".join([
        method, path, canonical_query, canonical_headers, signed_names, "UNSIGNED-PAYLOAD",
    ])
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256", amz_date, scope,
        hashlib.sha256(canonical_request.encode()).hexdigest(),
    ])
    k = _hmac(("AWS4" + secret_access_key).encode(), day)
    k = _hmac(k, region)
    k = _hmac(k, "s3")
    k = _hmac(k, "aws4_request")
    signature = hmac.new(k, string_to_sign.encode(), hashlib.sha256).hexdigest()
    return f"{parts.scheme}://{host}{path}?{canonical_query}&X-Amz-Signature={signature}"


# ── Requests ─────────────────────────────────────────────────────────────────


def check_path(path: str) -> str:
    """Validate a caller's path inside its project; return it unchanged."""
    if not path or len(path) > 512:
        raise HandoffError("path must be 1-512 characters")
    if not _PATH_RE.fullmatch(path):
        raise HandoffError("path may use only letters, digits, '.', '_', '-' and '/'")
    if path.startswith("/") or path.endswith("/") or "//" in path:
        raise HandoffError("path must be relative, with no empty segments")
    if any(seg in (".", "..") for seg in path.split("/")):
        raise HandoffError("path may not contain '.' or '..' segments")
    return path


def object_key(project: str, path: str) -> str:
    if not project or "/" in project:
        raise HandoffError("project is required and may not contain '/'")
    return f"{project}/{check_path(path)}"


def bucket_for(cfg: HandoffConfig, key_name: str, group_name: Optional[str] = None) -> str:
    bucket = cfg.key_buckets.get(key_name) or (cfg.key_buckets.get(group_name) if group_name else None)
    if not bucket:
        raise HandoffError(f"key '{key_name}' has no hand-off bucket", status=403)
    return bucket


def _clamp_expires(expires_in: Optional[int]) -> int:
    if expires_in is None:
        return DEFAULT_EXPIRES
    if expires_in < 60 or expires_in > MAX_EXPIRES:
        raise HandoffError(f"expires_in must be 60-{MAX_EXPIRES} seconds")
    return int(expires_in)


def make_url(
    cfg: HandoffConfig,
    *,
    key_name: str,
    project: str,
    path: str,
    method: str,
    group_name: Optional[str] = None,
    content_length: Optional[int] = None,
    sha256: Optional[str] = None,
    expires_in: Optional[int] = None,
    now: Optional[_dt.datetime] = None,
    bucket: Optional[str] = None,
) -> dict:
    """Build the presigned URL and what the caller must send with it.

    The caller has already been checked against ``project``. ``bucket``
    names the bucket outright instead of resolving it from the key: only the
    admin UI's routes pass it, and only a bucket listed in KEY_BUCKETS.
    """
    if not cfg.enabled:
        raise HandoffError("hand-off storage is not configured on this server", status=503)
    method = method.upper()
    if method not in ("PUT", "GET"):
        raise HandoffError("method must be PUT or GET")
    bucket = bucket or bucket_for(cfg, key_name, group_name)
    key = object_key(project, path)
    expires = _clamp_expires(expires_in)
    headers: dict[str, str] = {}
    if method == "PUT":
        if content_length is None or content_length < 0:
            raise HandoffError("content_length (bytes) is required for PUT")
        if content_length > cfg.max_bytes:
            raise HandoffError(f"content_length exceeds the {cfg.max_bytes}-byte limit", status=413)
        headers["Content-Length"] = str(int(content_length))
    if sha256 is not None and not _SHA256_RE.match(sha256):
        raise HandoffError("sha256 must be 64 lowercase hex characters")
    now = now or _dt.datetime.now(_dt.timezone.utc)
    url = presign(
        method=method, base_url=cfg.public_url, bucket=bucket, key=key,
        access_key_id=cfg.access_key_id, secret_access_key=cfg.secret_access_key,
        region=cfg.region, expires=expires, now=now, headers=headers,
    )
    out = {
        "method": method,
        "url": url,
        "bucket": bucket,
        "key": key,
        "expires_at": (now + _dt.timedelta(seconds=expires)).isoformat(),
        "headers": headers,
        "tag": f"file:{bucket}/{key}",
    }
    if sha256:
        out["sha256_tag"] = f"sha256:{sha256}"
    if method == "PUT":
        out["curl"] = "curl --fail -T <file> '<url>'  (the file must be exactly content_length bytes)"
    else:
        out["curl"] = "curl --fail -o <file> '<url>'"
    return out


def list_files(cfg: HandoffConfig, *, key_name: str, project: str, prefix: str = "",
               limit: int = 1000, timeout: float = 15.0,
               group_name: Optional[str] = None) -> dict:
    """List objects under ``<project>/<prefix>`` in the caller's bucket."""
    if not cfg.enabled:
        raise HandoffError("hand-off storage is not configured on this server", status=503)
    bucket = bucket_for(cfg, key_name, group_name)
    if prefix:
        check_path(prefix.rstrip("/"))
    if not project or "/" in project:
        raise HandoffError("project is required and may not contain '/'")
    files, truncated = list_objects(cfg, bucket=bucket, prefix=f"{project}/{prefix}",
                                    limit=limit, timeout=timeout)
    files = [{"path": f["key"][len(project) + 1:], **f} for f in files]
    return {"bucket": bucket, "project": project, "files": files, "truncated": truncated}


def list_objects(cfg: HandoffConfig, *, bucket: str, prefix: str = "", limit: int = 1000,
                 timeout: float = 15.0) -> tuple[list[dict], bool]:
    """Objects under ``prefix`` in ``bucket`` (no access check: callers do it).
    Returns ``([{key, size, last_modified, etag}], truncated)``."""
    limit = max(1, min(int(limit), 1000))
    url = presign(
        method="GET", base_url=cfg.internal_url, bucket=bucket, key="",
        access_key_id=cfg.access_key_id, secret_access_key=cfg.secret_access_key,
        region=cfg.region, expires=60,
        query={"list-type": "2", "prefix": prefix, "max-keys": str(limit)},
    )
    with urllib.request.urlopen(url, timeout=timeout) as r:
        root = ET.fromstring(r.read())
    ns = {"s3": root.tag.split("}")[0].strip("{")} if root.tag.startswith("{") else {}
    pfx = "s3:" if ns else ""

    def _text(el, name):
        found = el.find(f"{pfx}{name}", ns)
        return found.text if found is not None else None

    files = []
    for c in root.findall(f"{pfx}Contents", ns):
        files.append({
            "key": _text(c, "Key") or "",
            "size": int(_text(c, "Size") or 0),
            "last_modified": _text(c, "LastModified"),
            "etag": (_text(c, "ETag") or "").strip('"'),
        })
    truncated = (_text(root, "IsTruncated") or "false").lower() == "true"
    return files, truncated


_config: Optional[HandoffConfig] = None


def get_config() -> HandoffConfig:
    global _config
    if _config is None:
        _config = HandoffConfig.from_env()
    return _config
