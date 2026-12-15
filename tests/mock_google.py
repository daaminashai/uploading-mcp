"""A small stand-in for Google's OAuth and YouTube Data API endpoints, for tests. Runs in a thread on 127.0.0.1.

Behaves like the real thing where the client depends on it: device flow (pending, then approved), refresh tokens,
401 for stale access tokens, resumable uploads (308 + Range, status queries, Content-Range checks), videos.list,
videos.update (whole-part replacement), channels.list and playlistItems.list. Failure injection:
`fail_chunks` makes the N-th chunk PUT store half its bytes and answer 503; `expire_after` invalidates an access
token after that many API calls.
"""
from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


class Mock:
    def __init__(self):
        self.lock = threading.Lock()
        self.device_polls = 0
        self.pending_polls = 1               # answer authorization_pending this many times first
        self.access_tokens: dict[str, int] = {}   # token -> API calls made with it
        self.expire_after: int | None = None
        self.refreshes = 0
        self.revoked: list[str] = []
        self.sessions: dict[str, dict] = {}
        self.fail_chunks: set[int] = set()
        self.chunk_puts = 0
        self.videos: dict[str, dict] = {}
        self.last_update_body: dict | None = None
        self.insert_params: dict | None = None
        self._n = 0
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()

    def _id(self, prefix):
        self._n += 1
        return f"{prefix}{self._n}"

    def _handler(self):
        mock = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body=None, headers=None):
                data = json.dumps(body).encode() if body is not None else b""
                self.send_response(code)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                if body is not None:
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n) if n else b""

            def _form(self):
                return {k: v[0] for k, v in parse_qs(self._body().decode()).items()}

            def _gerr(self, code, reason, msg):
                self._send(code, {"error": {"code": code, "message": msg, "errors": [{"reason": reason}]}})

            def _authed(self):
                tok = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
                with mock.lock:
                    if tok not in mock.access_tokens:
                        self._gerr(401, "authError", "Invalid Credentials")
                        return False
                    mock.access_tokens[tok] += 1
                    if mock.expire_after and mock.access_tokens[tok] > mock.expire_after:
                        del mock.access_tokens[tok]
                        self._gerr(401, "authError", "Invalid Credentials")
                        return False
                return True

            def _new_access(self):
                tok = mock._id("at-")
                mock.access_tokens[tok] = 0
                return tok

            # ---- OAuth ----
            def do_POST(self):
                u = urlparse(self.path)
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                if u.path == "/device/code":
                    f = self._form()
                    if f.get("client_id") == "desktop-client":
                        return self._send(401, {"error": "invalid_client", "error_description": "Invalid client type."})
                    assert f.get("scope") == "https://www.googleapis.com/auth/youtube", f
                    return self._send(200, {"device_code": "dc-1", "user_code": "ABCD-EFGH",
                                            "verification_url": "https://www.google.com/device",
                                            "expires_in": 1800, "interval": 1})
                if u.path == "/token":
                    f = self._form()
                    if f["grant_type"] == "urn:ietf:params:oauth:grant-type:device_code":
                        mock.device_polls += 1
                        if mock.device_polls <= mock.pending_polls:
                            return self._send(428, {"error": "authorization_pending"})
                        return self._send(200, {"access_token": self._new_access(), "expires_in": 3599,
                                                "refresh_token": "rt-1", "scope": "https://www.googleapis.com/auth/youtube",
                                                "token_type": "Bearer"})
                    if f["grant_type"] == "refresh_token":
                        if f["refresh_token"] != "rt-1" or "rt-1" in mock.revoked:
                            return self._send(400, {"error": "invalid_grant", "error_description": "Token has been expired or revoked."})
                        mock.refreshes += 1
                        return self._send(200, {"access_token": self._new_access(), "expires_in": 3599})
                    return self._send(400, {"error": "unsupported_grant_type"})
                if u.path == "/revoke":
                    mock.revoked.append(self._form().get("token"))
                    return self._send(200, {})
                if u.path == "/upload/youtube/v3/videos":
                    if not self._authed():
                        return
                    if q.get("uploadType") != "resumable":
                        return self._gerr(400, "badRequest", "only resumable here")
                    meta = json.loads(self._body() or b"{}")
                    t = meta.get("snippet", {}).get("title", "")
                    if "<" in t or ">" in t or len(t) > 100:
                        return self._gerr(400, "invalidTitle", "The request metadata specifies an invalid video title.")
                    mock.insert_params = q
                    sid = mock._id("s")
                    mock.sessions[sid] = {"size": int(self.headers["X-Upload-Content-Length"]), "data": bytearray(),
                                          "meta": meta, "video": None,
                                          "ctype": self.headers.get("X-Upload-Content-Type")}
                    return self._send(200, None, {"Location": f"{mock.base}/upload/session/{sid}"})
                self._send(404, {"error": "not found"})

            def do_PUT(self):
                u = urlparse(self.path)
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                m = re.match(r"/upload/session/(\w+)$", u.path)
                if m:
                    s = mock.sessions.get(m.group(1))
                    if not s:
                        return self._send(404, {"error": "no such session"})
                    body = self._body()
                    cr = self.headers.get("Content-Range", "")
                    have = len(s["data"])
                    if s["video"]:
                        return self._send(201, s["video"])
                    if cr == f"bytes */{s['size']}":
                        return self._send(308, None, {"Range": f"bytes=0-{have - 1}"} if have else {})
                    mm = re.match(r"bytes (\d+)-(\d+)/(\d+)$", cr)
                    assert mm, cr
                    a, b, total = map(int, mm.groups())
                    assert total == s["size"] and b - a + 1 == len(body), (cr, len(body))
                    with mock.lock:
                        mock.chunk_puts += 1
                        n = mock.chunk_puts
                    if a != have:                       # out of order: nothing stored, tell where we are
                        return self._send(308, None, {"Range": f"bytes=0-{have - 1}"} if have else {})
                    if n in mock.fail_chunks:
                        s["data"] += body[: len(body) // 2]
                        return self._send(503, {"error": {"code": 503, "message": "Backend Error",
                                                          "errors": [{"reason": "backendError"}]}})
                    s["data"] += body
                    if len(s["data"]) < s["size"]:
                        return self._send(308, None, {"Range": f"bytes=0-{len(s['data']) - 1}"})
                    vid = mock._id("vid")
                    meta = s["meta"]
                    v = {"kind": "youtube#video", "id": vid,
                         "snippet": {**meta.get("snippet", {}), "publishedAt": "2026-12-15T21:00:00Z",
                                     "channelId": "UCmock"},
                         "status": {"uploadStatus": "uploaded", "embeddable": True, "publicStatsViewable": True,
                                    "license": "youtube", "privacyStatus": "public", **meta.get("status", {})},
                         "contentDetails": {"duration": "PT2S"}}
                    s["video"] = v
                    mock.videos[vid] = {**v, "_bytes": bytes(s["data"])}
                    return self._send(201, v)
                if u.path == "/youtube/v3/videos":
                    if not self._authed():
                        return
                    body = json.loads(self._body())
                    mock.last_update_body = body
                    v = mock.videos.get(body["id"])
                    if not v:
                        return self._gerr(404, "videoNotFound", "Video not found")
                    for part in q["part"].split(","):
                        if part == "snippet" and not ("title" in body["snippet"] and "categoryId" in body["snippet"]):
                            return self._gerr(400, "invalidVideoMetadata", "title and categoryId are required")
                        v[part] = body[part]          # whole-part replacement, like the real API
                    out = {k: v[k] for k in ("kind", "id", *q["part"].split(","))}
                    return self._send(200, out)
                self._send(404, {"error": "not found"})

            def do_GET(self):
                u = urlparse(self.path)
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                if not self._authed():
                    return
                if u.path == "/youtube/v3/channels":
                    assert q.get("mine") == "true"
                    return self._send(200, {"items": [{
                        "id": "UCmock", "snippet": {"title": "Mock Channel", "customUrl": "@mock"},
                        "contentDetails": {"relatedPlaylists": {"uploads": "UUmock"}},
                        "statistics": {"subscriberCount": "42", "videoCount": str(len(mock.videos)),
                                       "hiddenSubscriberCount": False}}]})
                if u.path == "/youtube/v3/videos":
                    parts = q["part"].split(",")
                    items = []
                    for i in q["id"].split(","):
                        if i in mock.videos:
                            v = mock.videos[i]
                            item = {"kind": v["kind"], "id": i}
                            for p in parts:
                                if p == "processingDetails":
                                    item[p] = {"processingStatus": "succeeded"}
                                elif p == "status":
                                    item[p] = {k: x for k, x in v["status"].items() if k != "containsSyntheticMedia"}
                                elif p in v:
                                    item[p] = v[p]
                            items.append(item)
                    return self._send(200, {"items": items})
                if u.path == "/youtube/v3/playlistItems":
                    ids = list(reversed(list(mock.videos)))[: int(q.get("maxResults", 5))]
                    return self._send(200, {"items": [{"contentDetails": {"videoId": i}} for i in ids]})
                self._send(404, {"error": "not found"})

        return H
