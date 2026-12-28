"""Instagram Reels through Meta's Graph API.

Two kinds of access token work, and they decide how the video gets to Meta:

* Instagram Login token (starts with "IG"): talks to graph.instagram.com. Meta only fetches Reels from a public
  URL here, so the file is served for a few minutes from this machine by a throwaway HTTP server on an unguessable
  path (or you pass your own `video_url`). Get one in the Meta App Dashboard (Instagram > API setup with Instagram
  login > Generate token); it lasts 60 days and is refreshed automatically while in use.
* Facebook Login token (starts with "EAA"): talks to graph.facebook.com and uploads the local file directly
  (resumable upload to rupload.facebook.com). Needs the Instagram account linked to a Facebook Page.

Instagram has no private or draft state and its API has no publish time: a published Reel is public at once.
Scheduling is done here (see igqueue.py): the video is uploaded and processed when you schedule it, and only the
final "publish" call waits. Meta drops prepared uploads after 24 hours, so schedules can be at most 23 hours out.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import socket
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

import httpx

from . import auth, media

API_VERSION = os.environ.get("YT_SHORTS_IG_API_VERSION", "v27.0")
TOKEN_LIFETIME = 60 * 86400
REFRESH_EVERY = 7 * 86400
MAX_CAPTION, MAX_HASHTAGS, MAX_MENTIONS = 2200, 30, 20
POLL_WAITS = [3, 5, 5, 10, 10, 15, 15] + [30] * 40   # seconds between container status checks (~20 min max)

HINTS = {
    190: "The Instagram access token is invalid or expired. Get a new one and run `uploading-mcp ig-connect`.",
    2207042: "This account hit Instagram's publishing limit (posts per 24 hours). Try again later.",
    2207050: "Instagram has restricted this account. Check it in the Instagram app.",
    2207051: "Instagram flagged this as spam-like activity. Wait before posting again.",
    2207026: "Instagram can't read this video format. Use MP4/MOV with H.264 or HEVC video and AAC audio.",
    2207057: "The cover frame (thumb_offset) must be inside the video.",
    2207010: "The caption is too long (2200 characters max).",
    2207040: "The caption tags too many accounts (20 @mentions max).",
    2207052: "Meta couldn't download the video. If this machine serves it, its port must be reachable from the "
             "internet (open YT_SHORTS_IG_SERVE_PORT in any cloud firewall) or set YT_SHORTS_IG_PUBLIC_HOST.",
    9004: "Meta couldn't download the video. If this machine serves it, its port must be reachable from the "
          "internet (open YT_SHORTS_IG_SERVE_PORT in any cloud firewall) or set YT_SHORTS_IG_PUBLIC_HOST.",
    2207020: "The prepared upload expired (Meta keeps them 24 hours). Publish it again.",
    2207027: "The video isn't ready yet. Wait and publish again.",
}


class IGError(Exception):
    pass


class IGNotConnected(IGError):
    pass


class IGApiError(IGError):
    def __init__(self, status: int, code: int | None, subcode: int | None, message: str, transient: bool = False):
        self.status, self.code, self.subcode, self.transient = status, code, subcode, transient
        hint = HINTS.get(subcode) or HINTS.get(code)
        super().__init__(f"Instagram API error {status} (code {code}" + (f"/{subcode}" if subcode else "") +
                         f"): {message}" + (f" {hint}" if hint else ""))

    @classmethod
    def from_response(cls, r: httpx.Response) -> IGApiError:
        try:
            e = r.json().get("error") or {}
        except ValueError:
            e = {}
        msg = e.get("error_user_msg") or e.get("message") or r.text[:300]
        return cls(r.status_code, e.get("code"), e.get("error_subcode"), msg, bool(e.get("is_transient")))


# ---- token ------------------------------------------------------------------------------------------------------

def _token_path() -> Path:
    return auth.home() / "ig_token.json"


def load_token() -> dict | None:
    return auth._read(_token_path())


def is_connected() -> bool:
    return _token_path().exists()


def token_kind(token: str) -> str:
    t = token.strip()
    if t.startswith("EAA"):
        return "facebook"
    if t.startswith("IG"):
        return "instagram"
    raise IGError("That doesn't look like a Meta access token: Instagram Login tokens start with 'IG', "
                  "Facebook Login tokens with 'EAA'.")


def graph_base(kind: str) -> str:
    if kind == "facebook":
        return os.environ.get("YT_SHORTS_FB_GRAPH_BASE", "https://graph.facebook.com").rstrip("/")
    return os.environ.get("YT_SHORTS_IG_GRAPH_BASE", "https://graph.instagram.com").rstrip("/")


def connect(token: str, username: str | None = None, http: httpx.Client | None = None,
            ig_user_id: str | None = None, kind: str | None = None) -> dict:
    """Check a token, find the Instagram professional account behind it, and save both (0600).

    Tokens from Meta's Unified login (a business portfolio's system user) also work on graph.facebook.com but
    may not see the account through a Facebook Page; pass the account's Instagram ID (`ig_user_id`) for them."""
    token = token.strip()
    kind = kind or token_kind(token)
    http = http or httpx.Client(timeout=60)
    base = f"{graph_base(kind)}/{API_VERSION}"
    now = time.time()
    if kind == "instagram":
        r = http.get(f"{base}/me", params={"fields": "user_id,username,account_type,followers_count,media_count",
                                           "access_token": token})
        if r.status_code != 200:
            raise IGApiError.from_response(r)
        me = r.json()
        if username and me.get("username", "").lower() != username.lstrip("@").lower():
            raise IGError(f"This token belongs to @{me.get('username')}, not @{username.lstrip('@')}.")
        tok = {"kind": kind, "access_token": token, "user_id": str(me["user_id"]), "username": me.get("username"),
               "account_type": me.get("account_type"), "saved_at": now, "refreshed_at": now,
               "expires_at": now + TOKEN_LIFETIME}
    elif ig_user_id:
        r = http.get(f"{base}/{ig_user_id}", params={"fields": "id,username,name", "access_token": token})
        if r.status_code != 200:
            raise IGApiError.from_response(r)
        ig = r.json()
        if username and ig.get("username", "").lower() != username.lstrip("@").lower():
            raise IGError(f"Instagram ID {ig_user_id} is @{ig.get('username')}, not @{username.lstrip('@')}.")
        tok = {"kind": kind, "access_token": token, "user_id": str(ig["id"]), "username": ig.get("username"),
               "saved_at": now, "refreshed_at": now, "expires_at": None}
    else:
        r = http.get(f"{base}/me/accounts", params={
            "fields": "name,instagram_business_account{id,username}", "limit": 100, "access_token": token})
        if r.status_code != 200:
            raise IGApiError.from_response(r)
        found = [(p.get("name"), p["instagram_business_account"]) for p in r.json().get("data", [])
                 if p.get("instagram_business_account")]
        if username:
            found = [f for f in found if f[1].get("username", "").lower() == username.lstrip("@").lower()]
        if not found:
            raise IGError("No Instagram professional account is linked to a Facebook Page this token can see"
                          + (f" with the username @{username.lstrip('@')}" if username else "") +
                          ". For a Unified login (business portfolio) token, pass the account's Instagram ID "
                          "with --ig-user-id.")
        if len(found) > 1:
            raise IGError("This token can post to several Instagram accounts: " +
                          ", ".join("@" + f[1].get("username", "?") for f in found) + ". Pick one with --username.")
        page, ig = found[0]
        tok = {"kind": kind, "access_token": token, "user_id": str(ig["id"]), "username": ig.get("username"),
               "page": page, "saved_at": now, "refreshed_at": now, "expires_at": None}
    if kind == "facebook":
        tok["expires_at"] = _facebook_token_expiry(http, base, token)
    auth._write_private(_token_path(), tok)
    return {k: v for k, v in tok.items() if k != "access_token"}


def _debug_token(http: httpx.Client, base: str, token: str) -> dict:
    """What Meta says about a Facebook Login token (expires_at, data_access_expires_at, ...), or {} if it won't say."""
    try:
        r = http.get(f"{base}/debug_token", params={"input_token": token, "access_token": token})
        return (r.json().get("data") or {}) if r.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        return {}


def _facebook_token_expiry(http: httpx.Client, base: str, token: str) -> float | None:
    """When a Facebook Login token stops working (epoch seconds), or None if it never expires or Meta won't say.
    Tokens that do expire can't be refreshed without the app secret, so we only warn."""
    exp = _debug_token(http, base, token).get("expires_at")
    return float(exp) if exp else None


def disconnect() -> bool:
    p = _token_path()
    had = p.exists()
    p.unlink(missing_ok=True)
    return had


def current_token(http: httpx.Client | None = None) -> dict:
    """The saved token, refreshed first if it is an Instagram Login token due for it."""
    tok = load_token()
    if not tok:
        raise IGNotConnected("No Instagram account is connected. Get an access token for it (see the README: "
                             "Instagram setup) and run `uploading-mcp ig-connect`.")
    now = time.time()
    if tok.get("expires_at") and tok["expires_at"] < now:
        raise IGNotConnected("The saved Instagram token has expired. Get a new one and run "
                             "`uploading-mcp ig-connect`.")
    if tok["kind"] == "instagram" and now - tok.get("refreshed_at", 0) > REFRESH_EVERY:
        http = http or httpx.Client(timeout=60)
        r = http.get(f"{graph_base('instagram')}/refresh_access_token",
                     params={"grant_type": "ig_refresh_token", "access_token": tok["access_token"]})
        if r.status_code == 200:
            j = r.json()
            tok.update(access_token=j["access_token"], refreshed_at=now,
                       expires_at=now + int(j.get("expires_in", TOKEN_LIFETIME)))
            auth._write_private(_token_path(), tok)
        else:
            err = IGApiError.from_response(r)
            if err.code == 190:
                raise IGNotConnected(str(err))
            # anything else (e.g. token younger than 24 h): keep using the current one
    return tok


# ---- Graph API client ----------------------------------------------------------------------------------------

class Graph:
    def __init__(self, http: httpx.Client | None = None, sleep=time.sleep):
        self.http = http or httpx.Client(timeout=httpx.Timeout(120, connect=30))
        self._sleep = sleep

    @property
    def token(self) -> dict:
        return current_token(self.http)

    def _url(self, path: str, tok: dict) -> str:
        return f"{graph_base(tok['kind'])}/{API_VERSION}/{path.lstrip('/')}"

    def call(self, method: str, path: str, **params) -> dict:
        tok = self.token
        params = {k: v for k, v in params.items() if v is not None}
        for attempt in range(3):
            try:
                if method == "GET":
                    r = self.http.get(self._url(path, tok), params={**params, "access_token": tok["access_token"]})
                else:
                    r = self.http.post(self._url(path, tok), data={**params, "access_token": tok["access_token"]})
            except httpx.TransportError:
                if attempt == 2:
                    raise
                self._sleep(2 ** attempt)
                continue
            if r.status_code >= 500 and attempt < 2:
                self._sleep(2 ** attempt)
                continue
            if r.status_code >= 400:
                raise IGApiError.from_response(r)
            return r.json()
        raise IGError("unreachable")

    # -- reads --
    def account(self) -> dict:
        tok = self.token
        if tok["kind"] == "instagram":
            return self.call("GET", "me", fields="user_id,username,name,account_type,followers_count,media_count")
        return self.call("GET", tok["user_id"], fields="id,username,name,followers_count,media_count")

    def publishing_limit(self) -> dict:
        j = self.call("GET", f"{self.token['user_id']}/content_publishing_limit", fields="quota_usage,config")
        d = (j.get("data") or [{}])[0]
        return {"used": d.get("quota_usage"), "limit": (d.get("config") or {}).get("quota_total"),
                "window_hours": ((d.get("config") or {}).get("quota_duration") or 86400) // 3600}

    def recent_media(self, n: int = 10) -> list[dict]:
        j = self.call("GET", f"{self.token['user_id']}/media", limit=max(1, min(n, 50)),
                      fields="id,caption,media_type,permalink,shortcode,timestamp,like_count,comments_count")
        return j.get("data") or []

    def media(self, media_id: str) -> dict:
        return self.call("GET", media_id, fields="id,media_type,permalink,shortcode,timestamp,caption")

    def container_status(self, container_id: str) -> dict:
        return self.call("GET", container_id, fields="status_code,status")

    # -- writes --
    def create_reel_container(self, caption: str, **params) -> dict:
        return self.call("POST", f"{self.token['user_id']}/media", media_type="REELS", caption=caption, **params)

    def upload_file(self, uri: str, path: Path) -> None:
        """Resumable upload of a local file to the rupload URI a container returned (Facebook Login tokens)."""
        size = path.stat().st_size
        tok = self.token

        def chunks():
            with open(path, "rb") as f:
                while block := f.read(1024 * 1024):
                    yield block

        for attempt in range(3):
            try:
                r = self.http.post(uri, content=chunks(), headers={
                    "Authorization": f"OAuth {tok['access_token']}", "offset": "0", "file_size": str(size),
                    "Content-Length": str(size)}, timeout=httpx.Timeout(600, connect=30))
            except httpx.TransportError:
                if attempt == 2:
                    raise
                self._sleep(2 ** attempt)
                continue
            if r.status_code >= 500 and attempt < 2:
                self._sleep(2 ** attempt)
                continue
            try:
                j = r.json()
            except ValueError:
                j = {}
            if r.status_code == 200 and j.get("success"):
                return
            dbg = j.get("debug_info") or {}
            raise IGError(f"Uploading the video to Instagram failed (HTTP {r.status_code}): "
                          f"{dbg.get('message') or j or r.text[:300]}")

    def wait_until_ready(self, container_id: str) -> None:
        for wait in POLL_WAITS:
            st = self.container_status(container_id)
            code = st.get("status_code")
            if code in ("FINISHED", "PUBLISHED"):
                return
            if code in ("ERROR", "EXPIRED"):
                raise IGError(f"Instagram couldn't process the video ({code}): {st.get('status') or 'no details'}")
            self._sleep(wait)
        raise IGError(f"Instagram was still processing the video after {sum(POLL_WAITS) // 60} minutes "
                      f"(container {container_id}). Check later with `uploading-mcp ig-status {container_id}`.")

    def publish(self, container_id: str) -> dict:
        for attempt in range(4):
            try:
                j = self.call("POST", f"{self.token['user_id']}/media_publish", creation_id=container_id)
                break
            except IGApiError as e:
                if e.subcode in (2207027, 2207008) and attempt < 3:   # not ready yet / container not found yet
                    self._sleep(30)
                    continue
                raise
        m = self.media(j["id"])
        if j.get("config_issue"):
            m["config_issue"] = j["config_issue"]
        return m


# ---- serving a local file to Meta -----------------------------------------------------------------------------

def public_host() -> str:
    env = os.environ.get("YT_SHORTS_IG_PUBLIC_HOST")
    if env:
        return env
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:   # no packet is sent; this picks the route
        s.connect(("8.8.8.8", 53))
        return s.getsockname()[0]


class TempFileServer:
    """Serve one file over HTTP on an unguessable path while Meta downloads it, then stop."""

    def __init__(self, path: Path, port: int | None = None, host: str | None = None):
        self.path = Path(path)
        self.port = int(port if port is not None else os.environ.get("YT_SHORTS_IG_SERVE_PORT", "8742"))
        self.host = host
        self.secret = secrets.token_urlsafe(24)
        self.hits: list[str] = []

    def __enter__(self) -> TempFileServer:  # noqa: PYI034
        outer, size = self, self.path.stat().st_size
        route = f"/{self.secret}/{quote(self.path.name)}"

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _serve(self, body: bool):
                if self.path.split("?")[0] != route:
                    self.send_error(404)
                    return
                outer.hits.append(f"{self.command} {self.headers.get('Range', '')}".strip())
                start, end = 0, size - 1
                m = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range", ""))
                if m and (m.group(1) or m.group(2)):
                    if m.group(1):
                        start = int(m.group(1))
                        end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
                    else:
                        start = max(0, size - int(m.group(2)))
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                else:
                    self.send_response(200)
                self.send_header("Content-Type", "video/mp4" if outer.path.suffix.lower() != ".mov"
                                 else "video/quicktime")
                self.send_header("Content-Length", str(end - start + 1))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                if body:
                    with open(outer.path, "rb") as f:
                        f.seek(start)
                        left = end - start + 1
                        while left > 0 and (block := f.read(min(1 << 20, left))):
                            self.wfile.write(block)
                            left -= len(block)

            def do_GET(self):
                self._serve(True)

            def do_HEAD(self):
                self._serve(False)

        bind = os.environ.get("YT_SHORTS_IG_BIND", "0.0.0.0")
        try:
            self.server = ThreadingHTTPServer((bind, self.port), H)
        except OSError as e:
            raise IGError(f"Couldn't open port {self.port} to serve the video to Meta ({e}). Set "
                          "YT_SHORTS_IG_SERVE_PORT to a free port.")
        self.port = self.server.server_port
        self.url = f"http://{self.host or public_host()}:{self.port}{route}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


# ---- operations ------------------------------------------------------------------------------------------------

_graph: Graph | None = None


def graph() -> Graph:
    global _graph
    if _graph is None:
        _graph = Graph()
    return _graph


def check_caption(caption: str) -> list[str]:
    problems = []
    if len(caption) > MAX_CAPTION:
        problems.append(f"The caption is {len(caption)} characters; Instagram allows {MAX_CAPTION}.")
    tags = re.findall(r"(?<![\w&])#\w+", caption)
    if len(tags) > MAX_HASHTAGS:
        problems.append(f"The caption has {len(tags)} hashtags; Instagram allows {MAX_HASHTAGS}.")
    mentions = re.findall(r"(?<![\w.])@[A-Za-z0-9_.]+", caption)
    if len(mentions) > MAX_MENTIONS:
        problems.append(f"The caption tags {len(mentions)} accounts; Instagram allows {MAX_MENTIONS}.")
    return problems


def check_reel(path: str) -> dict:
    info = media.probe(path)
    problems, warnings = media.reel_check(info)
    return {"ok": not problems, "problems": problems, "warnings": warnings, "file": info}


def account_info() -> dict:
    tok = current_token()
    g = graph()
    acct = g.account()
    out = {"connected": True, "username": acct.get("username"), "name": acct.get("name"),
           "account_type": acct.get("account_type") or tok.get("account_type"),
           "url": f"https://www.instagram.com/{acct.get('username')}/", "followers": acct.get("followers_count"),
           "posts": acct.get("media_count"), "token_kind": tok["kind"],
           "upload_method": ("trial reels: served from this machine by URL; normal reels: direct upload"
                             if tok["kind"] == "facebook" else "served from this machine by URL")}
    if tok.get("expires_at"):
        days = (tok["expires_at"] - time.time()) / 86400
        out["token_expires_in_days"] = round(days, 1)
        out["token_expires_on"] = time.strftime("%Y-%m-%d", time.localtime(tok["expires_at"]))
        if tok["kind"] == "facebook" and days < 14:
            out["warning"] = ("The Instagram token expires soon and can't renew itself. Make a new long-lived "
                              "token (README: Instagram setup) and run `uploading-mcp ig-connect` again.")
    if tok["kind"] == "facebook":
        # Even a token that never expires loses access to the account's data 90 days after the last Facebook
        # sign-in. Asked live, because signing in again moves the date.
        info = _debug_token(g.http, f"{graph_base('facebook')}/{API_VERSION}", tok["access_token"])
        if info.get("expires_at") == 0:
            out["token_expires_on"] = "never"
        access = info.get("data_access_expires_at")
        if access:
            days = (access - time.time()) / 86400
            out["data_access_expires_in_days"] = round(days, 1)
            out["data_access_expires_on"] = time.strftime("%Y-%m-%d", time.localtime(access))
            if days < 14:
                out.setdefault("warning", (
                    "Meta's 90-day data access for this token " + ("has ended" if days <= 0 else "ends soon") +
                    ". Sign in with Facebook again to renew it (README: Instagram setup, 1b) and run "
                    "`uploading-mcp ig-connect` with the new token."))
    try:
        out["publishing_limit"] = g.publishing_limit()
    except IGApiError:
        pass
    return out


def container_params(trial: bool = True, trial_graduation: str = "manual", share_to_feed: bool | None = None,
                     thumb_offset_s: float | None = None, audio_name: str | None = None,
                     collaborators: list[str] | None = None, ai_generated: bool = False) -> dict:
    """Extra Reel container fields. Trial reels (the default) are shown to non-followers first; they reach
    followers when you share them in the Instagram app ("manual") or by themselves if they do well ("auto")."""
    p: dict = {}
    if trial:
        strategies = {"manual": "MANUAL", "auto": "SS_PERFORMANCE"}
        if trial_graduation not in strategies:
            raise ValueError("trial_graduation must be 'manual' or 'auto'.")
        p["trial_params"] = json.dumps({"graduation_strategy": strategies[trial_graduation]})
    if share_to_feed is not None:
        p["share_to_feed"] = "true" if share_to_feed else "false"
    elif not trial:
        p["share_to_feed"] = "true"
    if thumb_offset_s is not None:
        p["thumb_offset"] = str(round(thumb_offset_s * 1000))
    if audio_name:
        p["audio_name"] = audio_name
    if collaborators:
        names = [c.strip().lstrip("@") for c in collaborators if c.strip()]
        if len(names) > 3:
            raise ValueError("Instagram allows at most 3 collaborators.")
        p["collaborators"] = json.dumps(names)
    if ai_generated:
        p["is_ai_generated"] = "true"
    return p


def prepare_reel(path: str, caption: str = "", *, video_url: str | None = None, method: str = "auto",
                 **params) -> dict:
    """Get a Reel uploaded and processed by Instagram, ready to publish. Returns {container_id, ...}.

    method: "auto" (direct upload with a Facebook Login token, else serve the file from here), "upload", "serve".
    With `video_url`, Meta fetches that public URL instead and the local file is only checked."""
    check = check_reel(path)
    if check["problems"]:
        raise ValueError("Instagram won't take this file: " + " ".join(check["problems"]))
    cap_problems = check_caption(caption)
    if cap_problems:
        raise ValueError(" ".join(cap_problems))
    g = graph()
    tok = g.token
    extra = container_params(**params)
    file = Path(check["file"]["path"])
    notes = list(check["warnings"])
    with tempfile.TemporaryDirectory(prefix="reel-") as tmp:
        if not video_url and media.needs_faststart(file):
            file = media.faststart_copy(file, Path(tmp))
            notes.append("Moved the MP4 index (moov atom) to the front, as Meta asks; the video and audio were "
                         "copied as they are, not re-encoded.")
        c, method = _send(g, tok, file, caption, extra, video_url, method)
    return {"container_id": c["id"], "method": method, "warnings": notes, "file": check["file"]["path"],
            "settings": {k: v for k, v in extra.items()}, "prepared_at": time.time()}


def _send(g: Graph, tok: dict, file: Path, caption: str, extra: dict, video_url: str | None, method: str):
    trial = "trial_params" in extra
    if video_url:
        method = "url"
    elif method == "auto":
        # Meta's direct upload refuses trial reels (rupload answers ProcessingFailedError, seen 2026-12-17),
        # so those are fetched by URL from this machine even with a Facebook Login token.
        method = "upload" if tok["kind"] == "facebook" and not trial else "serve"
    if method == "upload":
        if trial:
            raise ValueError("Meta rejects direct uploads of trial reels. Use method 'auto' or 'serve' (Meta fetches "
                             "the file from this machine on port 8742), or pass video_url.")
        c = g.create_reel_container(caption, upload_type="resumable", **extra)
        if not c.get("uri"):
            raise IGError("Instagram didn't return an upload URL. Direct uploads need a Facebook Login token; "
                          "with an Instagram Login token use method='serve' or pass video_url.")
        g.upload_file(c["uri"], file)
        g.wait_until_ready(c["id"])
    elif method == "url":
        c = g.create_reel_container(caption, video_url=video_url, **extra)
        g.wait_until_ready(c["id"])
    elif method == "serve":
        with TempFileServer(file) as srv:
            c = g.create_reel_container(caption, video_url=srv.url, **extra)
            g.wait_until_ready(c["id"])
            if not srv.hits:
                raise IGError("Instagram reported the video ready but never downloaded it; not publishing.")
    else:
        raise ValueError("method must be auto, upload or serve")
    return c, method


def publish_container(container_id: str) -> dict:
    m = graph().publish(container_id)
    return {"media_id": m.get("id"), "url": m.get("permalink"), "shortcode": m.get("shortcode"),
            "published_at": m.get("timestamp"), **({"config_issue": m["config_issue"]} if "config_issue" in m else {})}


def recent_posts(n: int = 10) -> dict:
    return {"posts": [{"media_id": p.get("id"), "type": p.get("media_type"), "url": p.get("permalink"),
                       "published_at": p.get("timestamp"), "likes": p.get("like_count"),
                       "comments": p.get("comments_count"), "caption": (p.get("caption") or "")[:120]}
                      for p in graph().recent_media(n)]}
