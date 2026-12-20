# -*- coding: utf-8 -*-
"""A small in-memory stand-in for Cloudflare R2 (tests only, not packaged).

Two listeners:
  API     path-style S3: PUT / GET / HEAD / DELETE, list v2, multi-delete,
          CopyObject, multipart (incl. UploadPartCopy), conditional writes.
  public  what pub-xxxx.r2.dev does for ONE bucket: anonymous GET / HEAD with
          Range, no listing.

It exists so the real R2Client + boto3 code runs unchanged in the tests. The
conditional-write and one-write-per-second rules follow Cloudflare's
documentation; they were not measured against the real service.

    python fake_r2.py --api 9100 --public 9101 --bucket test
"""

import argparse
import hashlib
import json
import re
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape

HEADERS = ("Content-Type", "Cache-Control", "Content-Disposition")


class Store:
    def __init__(self, page_size=1000, writes_per_second=None):
        self.objects = {}       # (bucket, key) -> dict
        self.uploads = {}       # upload id -> dict
        self.log = []           # (side, method, key, status, note)
        self.lock = threading.RLock()
        self.page_size = page_size
        self.writes_per_second = writes_per_second
        self.last_write = {}
        self.fail_after = None  # drop every write after N successful ones
        self.fail_times = None  # ...but only this many, then work again

    def keys(self, bucket):
        return sorted(k for b, k in self.objects if b == bucket)


def _dechunk(body):
    """Decode the aws-chunked encoding newer SDKs may use."""
    out, pos = b"", 0
    while pos < len(body):
        eol = body.index(b"\r\n", pos)
        size = int(body[pos:eol].split(b";")[0], 16)
        if size == 0:
            break
        out += body[eol + 2:eol + 2 + size]
        pos = eol + 2 + size + 2
    return out


class Base(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    store = None
    side = ""

    def log_message(self, *args):
        pass

    def reply(self, status, body=b"", headers=None, note=""):
        self.store.log.append(
            (self.side, self.command, getattr(self, "key", ""), status, note))
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        if "Content-Length" not in (headers or {}):
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def send_object(self, obj):
        data, total = obj["data"], len(obj["data"])
        headers = dict(obj["headers"])
        headers.update({"ETag": obj["etag"], "Accept-Ranges": "bytes",
                        "Last-Modified": formatdate(obj["mtime"], usegmt=True)})
        if self.side == "api":
            for k, v in obj["meta"].items():
                headers["x-amz-meta-" + k] = v
        status, note = 200, ""
        m = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range") or "")
        if m:
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2) or total - 1), total - 1)
            else:
                start, end = max(total - int(m.group(2)), 0), total - 1
            if start >= total:
                return self.reply(416)
            data = data[start:end + 1]
            headers["Content-Range"] = f"bytes {start}-{end}/{total}"
            status, note = 206, f"{start}-{end}"
        headers["Content-Length"] = str(len(data))
        self.reply(status, data, headers, note)


class Public(Base):
    side = "public"
    bucket = ""

    def do_GET(self):
        self.key = urllib.parse.unquote(
            urllib.parse.urlparse(self.path).path.lstrip("/"))
        with self.store.lock:
            obj = self.store.objects.get((self.bucket, self.key))
        if obj is None:
            return self.reply(404, b"Not found")
        self.send_object(obj)

    do_HEAD = do_GET


class Api(Base):
    side = "api"

    def _parse(self):
        url = urllib.parse.urlparse(self.path)
        self.q = dict(urllib.parse.parse_qsl(url.query, keep_blank_values=True))
        path = urllib.parse.unquote(url.path.lstrip("/"))
        self.bucket, _, self.key = path.partition("/")
        n = int(self.headers.get("Content-Length") or 0)
        self.body = self.rfile.read(n) if n else b""
        if "aws-chunked" in (self.headers.get("Content-Encoding") or ""):
            self.body = _dechunk(self.body)
        if not self.headers.get("Authorization"):
            self.error(400, "InvalidArgument", "Authorization")
            return False
        return True

    def error(self, status, code, message=""):
        self.reply(status, (
            '<?xml version="1.0" encoding="UTF-8"?><Error>'
            f"<Code>{code}</Code><Message>{escape(message)}</Message></Error>"
        ).encode("utf-8"), {"Content-Type": "application/xml"}, note=code)

    def _meta(self):
        return ({h: self.headers[h] for h in HEADERS if self.headers.get(h)},
                {k.lower()[11:]: v for k, v in self.headers.items()
                 if k.lower().startswith("x-amz-meta-")})

    def _injected(self):
        s = self.store
        if s.fail_after is None:
            return False
        if s.fail_after <= 0:
            if s.fail_times is not None:
                s.fail_times -= 1
                if s.fail_times <= 0:
                    s.fail_after = s.fail_times = None
            self.error(403, "AccessDenied", "injected failure")
            return True
        s.fail_after -= 1
        return False

    def _refused(self):
        """Conditional / rate / fault checks shared by all writes."""
        s, full = self.store, (self.bucket, self.key)
        if self._injected():
            return True
        now = time.monotonic()
        if s.writes_per_second and now - s.last_write.get(full, -1e9) \
                < 1.0 / s.writes_per_second:
            self.error(429, "TooManyRequests", "one write per second per key")
            return True
        cur = s.objects.get(full)
        if self.headers.get("If-None-Match") == "*" and cur is not None:
            self.error(412, "PreconditionFailed")
            return True
        want = self.headers.get("If-Match")
        if want and (cur is None or cur["etag"] != want):
            self.error(412, "PreconditionFailed")
            return True
        s.last_write[full] = now
        return False

    def _save(self, data, headers, meta, etag=None):
        obj = {"data": data, "headers": headers, "meta": meta,
               "etag": etag or f'"{hashlib.md5(data).hexdigest()}"',
               "mtime": time.time()}
        self.store.objects[(self.bucket, self.key)] = obj
        return obj

    def _source(self):
        src = urllib.parse.unquote(self.headers["x-amz-copy-source"])
        b, _, k = src.lstrip("/").partition("/")
        return self.store.objects.get((b, k))

    def do_HEAD(self):
        if not self._parse():
            return
        if not self.key:
            return self.reply(200)
        obj = self.store.objects.get((self.bucket, self.key))
        if obj is None:
            return self.reply(404)
        self.send_object(obj)

    def do_GET(self):
        if not self._parse():
            return
        if not self.key:
            return self._list()
        obj = self.store.objects.get((self.bucket, self.key))
        if obj is None:
            return self.error(404, "NoSuchKey")
        self.send_object(obj)

    def _list(self):
        prefix = self.q.get("prefix", "")
        after = self.q.get("continuation-token", "")
        keys = [k for k in self.store.keys(self.bucket)
                if k.startswith(prefix) and k > after]
        folders = ""
        if self.q.get("delimiter"):
            quote = urllib.parse.quote
            folders = "".join(
                f"<CommonPrefixes><Prefix>{quote(prefix + f + '/')}</Prefix>"
                "</CommonPrefixes>" for f in sorted(
                    {k[len(prefix):].split("/")[0] for k in keys
                     if "/" in k[len(prefix):]}))
            keys = [k for k in keys if "/" not in k[len(prefix):]]
        page = keys[:min(self.store.page_size,
                         int(self.q.get("max-keys") or 1000))]
        more = len(keys) > len(page)
        enc = urllib.parse.quote if self.q.get("encoding-type") == "url" \
            else escape
        rows = "".join(
            f"<Contents><Key>{enc(k)}</Key>"
            f"<Size>{len(self.store.objects[(self.bucket, k)]['data'])}</Size>"
            "<LastModified>2026-01-01T00:00:00.000Z</LastModified></Contents>"
            for k in page)
        token = (f"<NextContinuationToken>{escape(page[-1])}"
                 "</NextContinuationToken>") if more else ""
        self.reply(200, (
            '<?xml version="1.0" encoding="UTF-8"?><ListBucketResult>'
            f"<EncodingType>{self.q.get('encoding-type', '')}</EncodingType>"
            f"<IsTruncated>{str(more).lower()}</IsTruncated>{token}{rows}"
            f"{folders}"
            "</ListBucketResult>").encode("utf-8"),
            {"Content-Type": "application/xml"})

    def do_PUT(self):
        if not self._parse():
            return
        with self.store.lock:
            if "uploadId" in self.q:
                data = self.body
                if self.headers.get("x-amz-copy-source"):
                    data = self._source()["data"]
                    a, b = re.match(
                        r"bytes=(\d+)-(\d+)",
                        self.headers["x-amz-copy-source-range"]).groups()
                    data = data[int(a):int(b) + 1]
                etag = f'"{hashlib.md5(data).hexdigest()}"'
                self.store.uploads[self.q["uploadId"]]["parts"][
                    int(self.q["partNumber"])] = data
                if self.headers.get("x-amz-copy-source"):
                    return self.reply(200, (
                        f"<CopyPartResult><ETag>{escape(etag)}</ETag>"
                        "</CopyPartResult>").encode())
                return self.reply(200, headers={"ETag": etag})
            if self._refused():
                return
            headers, meta = self._meta()
            if self.headers.get("x-amz-copy-source"):
                src = self._source()
                if src is None:
                    return self.error(404, "NoSuchKey")
                if self.headers.get("x-amz-metadata-directive") != "REPLACE":
                    headers, meta = src["headers"], src["meta"]
                obj = self._save(src["data"], headers, meta)
                return self.reply(200, (
                    f"<CopyObjectResult><ETag>{escape(obj['etag'])}</ETag>"
                    "</CopyObjectResult>").encode(), note="copy")
            obj = self._save(self.body, headers, meta)
        self.reply(200, headers={"ETag": obj["etag"]})

    def do_POST(self):
        if not self._parse():
            return
        with self.store.lock:
            if "delete" in self.q:
                if self._injected():
                    return
                ns = re.sub(rb' xmlns="[^"]+"', b"", self.body)
                for el in ET.fromstring(ns).iter("Key"):
                    self.store.objects.pop((self.bucket, el.text), None)
                return self.reply(200, b"<DeleteResult></DeleteResult>",
                                  note="multi-delete")
            if "uploads" in self.q:
                uid = f"u{len(self.store.uploads) + 1}"
                headers, meta = self._meta()
                self.store.uploads[uid] = {"parts": {}, "headers": headers,
                                           "meta": meta}
                return self.reply(200, (
                    f"<InitiateMultipartUploadResult><UploadId>{uid}</UploadId>"
                    "</InitiateMultipartUploadResult>").encode())
            if "uploadId" in self.q:
                if self._refused():
                    return
                up = self.store.uploads.pop(self.q["uploadId"])
                data = b"".join(up["parts"][n] for n in sorted(up["parts"]))
                obj = self._save(data, up["headers"], up["meta"],
                                 f'"{hashlib.md5(data).hexdigest()}'
                                 f'-{len(up["parts"])}"')
                return self.reply(200, (
                    "<CompleteMultipartUploadResult>"
                    f"<ETag>{escape(obj['etag'])}</ETag>"
                    "</CompleteMultipartUploadResult>").encode(),
                    note="multipart")
        self.error(400, "InvalidRequest")

    def do_DELETE(self):
        if not self._parse():
            return
        if "uploadId" in self.q:
            self.store.uploads.pop(self.q["uploadId"], None)
        else:
            self.store.objects.pop((self.bucket, self.key), None)
        self.reply(204)


class FakeR2:
    """Both listeners on threads. Port 0 picks a free port."""

    def __init__(self, bucket="test", api_port=0, public_port=0, **options):
        self.store = Store(**options)
        self.bucket = bucket
        self._servers = [
            ThreadingHTTPServer(("127.0.0.1", port),
                                type(cls.__name__, (cls,),
                                     {"store": self.store, "bucket": bucket}))
            for cls, port in ((Api, api_port), (Public, public_port))]
        self.endpoint, self.public_url = (
            f"http://127.0.0.1:{s.server_address[1]}" for s in self._servers)
        for s in self._servers:
            threading.Thread(target=s.serve_forever, daemon=True).start()

    def settings(self, folder=""):
        return {"endpoint": self.endpoint, "public_url": self.public_url,
                "bucket": self.bucket, "folder": folder,
                "access_key": "local", "secret_key": "local", "region": "auto"}

    def close(self):
        for s in self._servers:
            s.shutdown()
            s.server_close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", type=int, default=9100)
    ap.add_argument("--public", type=int, default=9101)
    ap.add_argument("--bucket", default="test")
    ap.add_argument("--writes-per-second", type=float, default=None)
    ap.add_argument("--log", help="append every request to this file")
    a = ap.parse_args()
    srv = FakeR2(a.bucket, a.api, a.public,
                 writes_per_second=a.writes_per_second)
    print(srv.endpoint, srv.public_url, flush=True)
    done = 0
    while True:
        time.sleep(0.2)
        if a.log and len(srv.store.log) > done:
            rows, done = srv.store.log[done:], len(srv.store.log)
            with open(a.log, "a", encoding="utf-8") as fh:
                for row in rows:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
