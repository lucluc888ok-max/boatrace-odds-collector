"""保存先（Cloudflare R2 の非公開バケット）。外部ライブラリを使わずに S3 互換の署名をする。"""
from __future__ import annotations

import hashlib
import hmac
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qsl, quote, urlsplit
from xml.etree import ElementTree
from urllib.request import Request, urlopen

REGION = "auto"
SERVICE = "s3"


class StorageError(Exception):
    """保存に失敗した。中身や鍵はメッセージに入れない。"""


def _sign(key, message):
    return hmac.new(key, message.encode(), hashlib.sha256).digest()


def signed_headers(method, url, body, access_key, secret_key, now=None, extra=None, region=REGION):
    """AWS Signature Version 4 のヘッダーを作る。"""
    now = now or datetime.now(timezone.utc)
    stamp, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    parts = urlsplit(url)
    payload_hash = hashlib.sha256(body).hexdigest()
    headers = {"host": parts.netloc, "x-amz-content-sha256": payload_hash, "x-amz-date": stamp}
    headers.update({k.lower(): v for k, v in (extra or {}).items()})
    names = sorted(headers)
    canonical = "\n".join([
        method, quote(parts.path or "/", safe="/-_.~"), canonical_query(parts.query),
        "".join(f"{name}:{headers[name].strip()}\n" for name in names),
        ";".join(names), payload_hash,
    ])
    scope = f"{day}/{region}/{SERVICE}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    key = _sign(_sign(_sign(_sign(f"AWS4{secret_key}".encode(), day), region), SERVICE), "aws4_request")
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    headers["authorization"] = (f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
                                f"SignedHeaders={';'.join(names)}, Signature={signature}")
    return headers


def canonical_query(query):
    pairs = sorted(parse_qsl(query, keep_blank_values=True))
    return "&".join(f"{quote(k, safe='-_.~')}={quote(v, safe='-_.~')}" for k, v in pairs)


class R2Store:
    def __init__(self, endpoint, bucket, access_key, secret_key, opener=urlopen):
        if not all([endpoint, bucket, access_key, secret_key]):
            raise StorageError("保存先の設定（Secrets）が足りません")
        self.base = f"{endpoint.rstrip('/')}/{bucket}"
        self.access_key, self.secret_key, self.opener = access_key, secret_key, opener

    @classmethod
    def from_env(cls):
        return cls(os.environ.get("ODDS_R2_ENDPOINT_URL"), os.environ.get("ODDS_R2_BUCKET"),
                   os.environ.get("ODDS_R2_ACCESS_KEY_ID"), os.environ.get("ODDS_R2_SECRET_ACCESS_KEY"))

    def _request(self, method, key, body=b"", content_type=None, query="", read=False):
        url = f"{self.base}/{quote(key, safe='/-_.~=')}"
        if query:
            url += "?" + canonical_query(query)
        extra = {"content-type": content_type} if content_type else None
        headers = signed_headers(method, url, body, self.access_key, self.secret_key, extra=extra)
        headers.pop("host")
        request = Request(url, data=body if method == "PUT" else None, method=method, headers=headers)
        for attempt in range(3):
            try:
                with self.opener(request, timeout=30) as response:
                    return response.read() if read else response.status
            except HTTPError as error:
                if method == "HEAD" and error.code == 404:
                    return 404
                if error.code in {401, 403}:
                    raise StorageError(f"保存先に拒否されました（HTTP {error.code}）") from None
                if attempt == 2 or error.code < 500:
                    raise StorageError(f"保存に失敗しました（HTTP {error.code}）") from None
            except OSError:
                if attempt == 2:
                    raise StorageError("保存先に接続できませんでした") from None
        return None

    def put(self, key, body, content_type="application/octet-stream"):
        self._request("PUT", key, body, content_type)

    def exists(self, key):
        return self._request("HEAD", key) == 200

    def get(self, key):
        return self._request("GET", key, read=True)

    def list(self, prefix):
        """prefix で始まるキーを全部返す（ListObjectsV2）。"""
        keys, token = [], None
        namespace = "{http://s3.amazonaws.com/doc/2006-03-01/}"
        while True:
            query = f"list-type=2&prefix={quote(prefix, safe='')}"
            if token:
                query += f"&continuation-token={quote(token, safe='')}"
            root = ElementTree.fromstring(self._request("GET", "", query=query, read=True))
            keys += [node.text for node in root.iter(f"{namespace}Key")]
            truncated = root.findtext(f"{namespace}IsTruncated") == "true"
            token = root.findtext(f"{namespace}NextContinuationToken")
            if not truncated or not token:
                return keys


class LocalStore:
    """テストと手元の確認用。"""

    def __init__(self, root):
        self.root = Path(root)

    def put(self, key, body, content_type=None):
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)

    def exists(self, key):
        return (self.root / key).exists()

    def get(self, key):
        return (self.root / key).read_bytes()

    def list(self, prefix):
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*")
                      if p.is_file() and str(p.relative_to(self.root)).startswith(prefix))
