"""A stand-in for Meta's Graph API (graph.instagram.com, graph.facebook.com and rupload.facebook.com), for tests.

It behaves like the real thing where the client depends on it:
- token checks (code 190), Instagram token refresh, /me and /me/accounts lookups;
- Reel containers by resumable upload (bytes POSTed with OAuth, offset and file_size headers) or by video_url, which
  the mock downloads itself, like Meta does (one ranged request, then the whole file);
- container status IN_PROGRESS for a few polls, then FINISHED (or ERROR on request);
- media_publish (refused until FINISHED, or past the daily limit), media reads and lists, publishing quota.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

V = "v27.0"
IG_USER = "17841400000000001"
PAGE = "1394600000000001"


class MetaMock:
    def __init__(self):
        self.tokens = {"IGAAgood": "instagram", "EAAgood": "facebook", "EAApage": "facebook"}
        self.pages = [{"id": PAGE, "name": "Hack Club Projects", "access_token": "EAApage",
                       "tasks": ["MANAGE", "CREATE_CONTENT"], "link": f"https://www.facebook.com/{PAGE}",
                       "instagram_business_account": {"id": IG_USER, "username": "projects.hackclub"}}]
        self.permissions = ["pages_show_list", "pages_read_engagement", "pages_manage_posts"]
        self.fb_reels: dict[str, dict] = {}
        self.refreshes = 0
        self.containers: dict[str, dict] = {}
        self.media: dict[str, dict] = {}
        self.polls_before_ready = 2
        self.fail_processing = False
        self.publish_limit = 50
        self.fb_token_expires_at = 0           # debug_token: 0 = never expires
        self.fb_data_access_expires_at = 0     # debug_token: 0 = no limit (system user tokens)
        self.fetch_log: list[str] = []
        self.calls: list[str] = []
        self._n = 0
        self.lock = threading.Lock()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()

    def _id(self, prefix):
        with self.lock:
            self._n += 1
            return f"{prefix}{self._n}"

    def _fetch(self, cid, url):
        c = self.containers[cid]
        try:
            req = urllib.request.Request(url, headers={"Range": "bytes=0-1023"})
            with urllib.request.urlopen(req, timeout=10) as r:   # servers may ignore Range (200)
                head = r.read(1024)
                assert r.status in (200, 206) and len(head) == 1024, (r.status, len(head))
                c["range_status"] = r.status
            with urllib.request.urlopen(url, timeout=30) as r:
                c["bytes"] = r.read()
            assert c["bytes"][:1024] == head
            self.fetch_log.append(url)
            c["state"] = "uploaded"
        except Exception as e:  # noqa: BLE001
            c.update(state="error", status_text=f"2207052: media download failed: {e}")

    def _handler(self):
        m = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _err(self, msg, ecode, sub=None, http=400):
                e = {"message": msg, "type": "OAuthException", "code": ecode, "fbtrace_id": "x"}
                if sub:
                    e["error_subcode"] = sub
                self._send(http, {"error": e})

            def _args(self, body: bytes = b""):
                u = urlparse(self.path)
                a = {k: v[0] for k, v in parse_qs(u.query).items()}
                if body:
                    a.update({k: v[0] for k, v in parse_qs(body.decode()).items()})
                return u.path, a

            def _kind(self, a):
                k = m.tokens.get(a.get("access_token", ""))
                if not k:
                    self._err("Error validating access token: Session has expired", 190, http=400)
                return k

            def do_GET(self):
                path, a = self._args()
                m.calls.append(f"GET {path}")
                if path == "/refresh_access_token":
                    if a.get("grant_type") != "ig_refresh_token":
                        return self._err("bad grant_type", 100)
                    if not self._kind(a):
                        return None
                    m.refreshes += 1
                    new = f"IGAArefreshed{m.refreshes}"
                    m.tokens[new] = "instagram"
                    return self._send(200, {"access_token": new, "token_type": "bearer", "expires_in": 5184000})
                kind = self._kind(a)
                if not kind:
                    return
                parts = path.split("/")[2:]          # after /v27.0
                if parts == ["me"] and kind == "instagram":
                    return self._send(200, {"id": "app-scoped-1", "user_id": IG_USER, "username": "projects.hackclub",
                                            "account_type": "BUSINESS", "followers_count": 1234, "media_count": 10})
                if parts == ["me", "accounts"] and kind == "facebook":
                    return self._send(200, {"data": m.pages})
                if parts == ["me", "permissions"] and kind == "facebook":
                    return self._send(200, {"data": [{"permission": x, "status": "granted"} for x in m.permissions]})
                if parts == [PAGE]:
                    return self._send(200, {"id": PAGE, "followers_count": 77, "fan_count": 70})
                if len(parts) == 1 and parts[0] in m.fb_reels:
                    r = m.fb_reels[parts[0]]
                    r["polls"] += 1
                    done = r["state"] == "published" and r["polls"] > m.polls_before_ready
                    return self._send(200, {"id": parts[0], "permalink_url": f"/reel/{parts[0]}",
                                            "status": {"video_status": "ready" if done else "processing",
                                                       "publishing_phase": {"status": "complete" if done
                                                                            else "not_started"}}})
                if parts == ["debug_token"]:
                    return self._send(200, {"data": {
                        "is_valid": True, "expires_at": m.fb_token_expires_at,
                        "data_access_expires_at": m.fb_data_access_expires_at}})
                if parts == [IG_USER]:
                    return self._send(200, {"id": IG_USER, "username": "projects.hackclub", "followers_count": 1234,
                                            "media_count": 10})
                if parts == [IG_USER, "content_publishing_limit"]:
                    return self._send(200, {"data": [{"quota_usage": len(m.media),
                                                      "config": {"quota_total": m.publish_limit,
                                                                 "quota_duration": 86400}}]})
                if parts == [IG_USER, "media"]:
                    items = sorted(m.media.values(), key=lambda x: x["timestamp"], reverse=True)
                    return self._send(200, {"data": items[: int(a.get("limit", 25))]})
                if len(parts) == 1 and parts[0] in m.containers:
                    c = m.containers[parts[0]]
                    if c["state"] == "error" or (m.fail_processing and c["state"] == "uploaded"):
                        return self._send(200, {"id": parts[0], "status_code": "ERROR",
                                                "status": c.get("status_text", "2207026: unsupported format")})
                    if c["state"] == "published":
                        return self._send(200, {"id": parts[0], "status_code": "PUBLISHED", "status": "Published"})
                    if c["state"] == "uploaded":
                        c["polls"] += 1
                        if c["polls"] > m.polls_before_ready:
                            c["state"] = "ready"
                    code = "FINISHED" if c["state"] == "ready" else "IN_PROGRESS"
                    return self._send(200, {"id": parts[0], "status_code": code, "status": code.title()})
                if len(parts) == 1 and parts[0] in m.media:
                    return self._send(200, m.media[parts[0]])
                self._err(f"Unsupported get request: {path}", 100)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                if self.path.startswith(f"/ig-api-upload/{V}/"):
                    cid = self.path.rsplit("/", 1)[1]
                    m.calls.append(f"UPLOAD {cid}")
                    tok = (self.headers.get("Authorization") or "").removeprefix("OAuth ")
                    c = m.containers.get(cid)
                    if m.tokens.get(tok) != "facebook" or not c:
                        return self._send(400, {"debug_info": {"retriable": False, "type": "AuthError",
                                                               "message": "bad token or container"}})
                    if "trial_params" in c["params"]:   # what the real rupload did on 2026-12-17
                        return self._send(400, {"debug_info": {"retriable": False, "type": "ProcessingFailedError",
                                                               "message": "Request processing failed"}})
                    assert self.headers.get("offset") == "0" and int(self.headers["file_size"]) == len(body)
                    c.update(bytes=body, state="uploaded")
                    return self._send(200, {"success": True, "message": "Upload successful."})
                if self.path.startswith(f"/video-upload/{V}/"):
                    vid = self.path.rsplit("/", 1)[1]
                    m.calls.append(f"FBUPLOAD {vid}")
                    tok = (self.headers.get("Authorization") or "").removeprefix("OAuth ")
                    if tok != "EAApage" or vid not in m.fb_reels:
                        return self._send(400, {"debug_info": {"type": "AuthError", "message": "bad token"}})
                    assert self.headers.get("offset") == "0" and int(self.headers["file_size"]) == len(body)
                    m.fb_reels[vid].update(bytes=body, state="uploaded")
                    return self._send(200, {"success": True})
                path, a = self._args(body)
                m.calls.append(f"POST {path}")
                kind = self._kind(a)
                if not kind:
                    return
                parts = path.split("/")[2:]
                if parts == [IG_USER, "media"]:
                    assert a.get("media_type") == "REELS", a
                    if "trial_params" in a:
                        tp = json.loads(a["trial_params"])
                        if tp.get("graduation_strategy") not in ("MANUAL", "SS_PERFORMANCE"):
                            return self._err("Invalid parameter trial_params", 100)
                    if len(a.get("caption", "")) > 2200:
                        return self._err("The caption was too long", 400, 2207010)
                    cid = m._id("c")
                    m.containers[cid] = {"params": a, "state": "new", "polls": 0, "bytes": b""}
                    if a.get("upload_type") == "resumable":
                        if kind != "facebook":       # docs: resumable upload is Facebook Login only
                            return self._send(200, {"id": cid})
                        return self._send(200, {"id": cid, "uri": f"{m.base}/ig-api-upload/{V}/{cid}"})
                    if a.get("video_url"):
                        threading.Thread(target=m._fetch, args=(cid, a["video_url"]), daemon=True).start()
                        return self._send(200, {"id": cid})
                    return self._err("video_url or upload_type is required", 100)
                if parts == [PAGE, "video_reels"]:
                    if a.get("access_token") != "EAApage":
                        return self._err("A Page access token is required", 190)
                    if "pages_manage_posts" not in m.permissions:
                        return self._err("(#200) requires pages_manage_posts", 200)
                    if a.get("upload_phase") == "start":
                        vid = m._id("v")
                        m.fb_reels[vid] = {"state": "new", "polls": 0, "bytes": b""}
                        return self._send(200, {"video_id": vid, "upload_url": f"{m.base}/video-upload/{V}/{vid}"})
                    r = m.fb_reels.get(a.get("video_id", ""))
                    if a.get("upload_phase") == "finish" and r and r["state"] == "uploaded":
                        r.update(state="published", description=a.get("description"),
                                 video_state=a.get("video_state"))
                        return self._send(200, {"success": True})
                    return self._err("bad video_reels request", 100)
                if parts == [IG_USER, "media_publish"]:
                    c = m.containers.get(a.get("creation_id", ""))
                    if not c:
                        return self._err("Media ID is not available", 24, 2207006)
                    if len(m.media) >= m.publish_limit:
                        return self._err("Application request limit reached", 9, 2207042, http=400)
                    if c["state"] != "ready":
                        return self._err("Media ID is not available", 9007, 2207027)
                    c["state"] = "published"
                    mid = m._id("m")
                    sc = f"SC{mid}"
                    m.media[mid] = {"id": mid, "media_type": "VIDEO", "shortcode": sc, "caption": c["params"].get(
                        "caption", ""), "permalink": f"https://www.instagram.com/reel/{sc}/",
                        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S+0000", time.gmtime()) + f".{m._n:04d}"}
                    return self._send(200, {"id": mid})
                self._err(f"Unsupported post request: {path}", 100)

        return H
