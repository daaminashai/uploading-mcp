"""Facebook Page Reels through Meta's Graph API (the Reels Publishing API), with the same Facebook Login token
that posts to Instagram.

The token must carry `pages_show_list`, `pages_read_engagement` and `pages_manage_posts` (the app needs the
"Manage everything on your Page" use case for the last one). The Page's own access token is looked up from
/me/accounts each time and never stored.

Steps: POST /{page}/video_reels upload_phase=start -> {video_id, upload_url}; POST the bytes to upload_url;
POST /{page}/video_reels upload_phase=finish video_state=PUBLISHED; poll /{video_id}?fields=status until done.
Facebook has no private mode for Page Reels: a finished Reel is public on the Page.
"""
from __future__ import annotations

import tempfile
import time
from pathlib import Path

import httpx

from . import instagram, media
from .instagram import API_VERSION, IGApiError, IGError, graph_base

NEEDED = ("pages_show_list", "pages_read_engagement", "pages_manage_posts")
MIN_S, MAX_S = 3, 90                      # Facebook Reels length limits
MAX_DESCRIPTION = 2200
POLL_WAITS = [3, 5, 5, 10, 10, 15, 15] + [30] * 40


class FBError(IGError):
    pass


class FacebookPage:
    def __init__(self, page: str | None = None, http: httpx.Client | None = None, sleep=time.sleep):
        self.http = http or httpx.Client(timeout=httpx.Timeout(120, connect=30))
        self._sleep = sleep
        tok = instagram.current_token(self.http)
        if tok["kind"] != "facebook":
            raise FBError("Facebook Page posting needs a Facebook Login token (starts with 'EAA'); the saved one is "
                          "an Instagram Login token.")
        self.user_token = tok["access_token"]
        self.base = f"{graph_base('facebook')}/{API_VERSION}"
        self.want = page or tok.get("page")
        self._page: dict | None = None

    def _get(self, path: str, token: str, **params) -> dict:
        r = self.http.get(f"{self.base}/{path.lstrip('/')}", params={**params, "access_token": token})
        if r.status_code >= 400:
            raise IGApiError.from_response(r)
        return r.json()

    def _post(self, path: str, token: str, **params) -> dict:
        params = {k: v for k, v in params.items() if v is not None}
        r = self.http.post(f"{self.base}/{path.lstrip('/')}", data={**params, "access_token": token})
        if r.status_code >= 400:
            raise IGApiError.from_response(r)
        return r.json()

    def missing_permissions(self) -> list[str]:
        j = self._get("me/permissions", self.user_token)
        granted = {p["permission"] for p in j.get("data") or [] if p.get("status") == "granted"}
        return [p for p in NEEDED if p not in granted]

    @property
    def page(self) -> dict:
        """{id, name, link, access_token} of the Page, found by id or name among the Pages the token manages."""
        if self._page is None:
            j = self._get("me/accounts", self.user_token, fields="id,name,link,access_token,tasks", limit=100)
            pages = j.get("data") or []
            if self.want:
                hits = [p for p in pages if self.want in (p.get("id"), p.get("name"))]
            else:
                hits = pages
            if len(hits) != 1:
                names = ", ".join(f"{p.get('name')} ({p.get('id')})" for p in pages) or "none"
                raise FBError(f"Couldn't pick one Facebook Page ({self.want or 'none named'}); the token manages: "
                              f"{names}.")
            self._page = hits[0]
        return self._page

    def info(self) -> dict:
        p = self.page
        extra = self._get(p["id"], p["access_token"], fields="followers_count,fan_count")
        return {"page_id": p["id"], "name": p.get("name"), "url": p.get("link") or f"https://www.facebook.com/{p['id']}",
                "followers": extra.get("followers_count"), "likes": extra.get("fan_count"),
                "can_post": "CREATE_CONTENT" in (p.get("tasks") or []),
                "missing_permissions": self.missing_permissions()}

    def _upload(self, url: str, path: Path) -> None:
        size = path.stat().st_size

        def chunks():
            with open(path, "rb") as f:
                while block := f.read(1024 * 1024):
                    yield block

        for attempt in range(3):
            try:
                r = self.http.post(url, content=chunks(), headers={
                    "Authorization": f"OAuth {self.page['access_token']}", "offset": "0",
                    "file_size": str(size), "Content-Length": str(size)}, timeout=httpx.Timeout(600, connect=30))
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
            raise FBError(f"Uploading the video to Facebook failed (HTTP {r.status_code}): {j or r.text[:300]}")

    def status(self, video_id: str) -> dict:
        return self._get(video_id, self.page["access_token"], fields="status,permalink_url,created_time,description")

    def publish_reel(self, path: Path, description: str, title: str | None = None) -> dict:
        p = self.page
        start = self._post(f"{p['id']}/video_reels", p["access_token"], upload_phase="start")
        vid = start["video_id"]
        self._upload(start.get("upload_url") or f"https://rupload.facebook.com/video-upload/{API_VERSION}/{vid}", path)
        fin = self._post(f"{p['id']}/video_reels", p["access_token"], upload_phase="finish", video_id=vid,
                         video_state="PUBLISHED", description=description, title=title)
        if not fin.get("success", True):
            raise FBError(f"Facebook didn't accept the Reel for publishing: {fin}")
        st: dict = {}
        for wait in POLL_WAITS:
            st = self.status(vid)
            s = st.get("status") or {}
            if s.get("video_status") == "error" or (s.get("processing_phase") or {}).get("status") == "error":
                raise FBError(f"Facebook couldn't process the Reel {vid}: {s}")
            if (s.get("publishing_phase") or {}).get("status") == "complete" or s.get("video_status") == "ready":
                break
            self._sleep(wait)
        else:
            return {"video_id": vid, "state": "still processing", "status": st.get("status"),
                    "url": f"https://www.facebook.com/reel/{vid}"}
        link = st.get("permalink_url") or f"/reel/{vid}"
        return {"video_id": vid, "state": "published", "page": p.get("name"),
                "url": link if link.startswith("http") else f"https://www.facebook.com{link}",
                "status": st.get("status")}


# ---- operations ------------------------------------------------------------------------------------------------

def check_reel(path: str) -> dict:
    out = instagram.check_reel(path)
    d = out["file"].get("duration_s")
    if d is not None and not MIN_S <= d <= MAX_S:
        out["problems"].append(f"The video is {d:.1f} s; Facebook Reels must be {MIN_S}-{MAX_S} s.")
        out["ok"] = False
    return out


def page_info(page: str | None = None) -> dict:
    return FacebookPage(page).info()


def publish_reel(path: str, description: str = "", page: str | None = None, title: str | None = None) -> dict:
    check = check_reel(path)
    if check["problems"]:
        raise ValueError("Facebook won't take this file: " + " ".join(check["problems"]))
    if len(description) > MAX_DESCRIPTION:
        raise ValueError(f"The description is {len(description)} characters; keep it to {MAX_DESCRIPTION}.")
    fb = FacebookPage(page)
    missing = fb.missing_permissions()
    if missing:
        raise FBError("The saved Meta token can't post to a Facebook Page; it lacks " + ", ".join(missing) +
                      ". Add the app's 'Manage everything on your Page' use case, make a new token with those "
                      "permissions (README: Facebook Pages) and run `uploading-mcp ig-connect` again.")
    file = Path(check["file"]["path"])

    with tempfile.TemporaryDirectory(prefix="fbreel-") as tmp:
        if media.needs_faststart(file):
            file = media.faststart_copy(file, Path(tmp))
        out = fb.publish_reel(file, description, title)
    out["warnings"] = check["warnings"]
    return out


def reel_status(video_id: str, page: str | None = None) -> dict:
    return FacebookPage(page).status(video_id)
