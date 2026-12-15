"""Thin client for the YouTube Data API v3 REST endpoints this tool needs (no Google client library)."""
from __future__ import annotations

import os
import random
import re
import time
from pathlib import Path

import httpx

from . import auth

CHUNK = 8 * 1024 * 1024          # must be a multiple of 256 KiB
RETRYABLE = {500, 502, 503, 504}

# What an agent (or person) can do about the API errors people actually hit.
HINTS = {
    "quotaExceeded": "The Google Cloud project's daily YouTube quota is used up. It resets at midnight Pacific time.",
    "uploadLimitExceeded": "This channel hit YouTube's upload limit. Try again later (usually within 24 hours).",
    "youtubeSignupRequired": "The Google account that signed in has no YouTube channel. Create one, or reconnect "
                             "and choose the channel's brand account.",
    "accessNotConfigured": "The YouTube Data API v3 is not enabled in the Google Cloud project. Enable it under "
                           "APIs & Services > Library.",
    "SERVICE_DISABLED": "The YouTube Data API v3 is not enabled in the Google Cloud project. Enable it under "
                        "APIs & Services > Library.",
    "insufficientPermissions": "The saved sign-in lacks the YouTube scope. Reconnect.",
    "forbidden": "The connected account is not allowed to do this (wrong channel, or the video is not yours).",
    "videoNotFound": "No video with that id on the connected channel.",
    "invalidPublishAt": "publish_at must be in the future and the video must be private and never published.",
    "invalidCategoryId": "That category id doesn't exist (28 = Science & Technology, 22 = People & Blogs, "
                         "24 = Entertainment, 27 = Education).",
}


class ApiError(Exception):
    def __init__(self, status: int, reason: str, message: str):
        self.status, self.reason, self.message = status, reason, message
        hint = HINTS.get(reason)
        super().__init__(f"YouTube API error {status} ({reason}): {message}" + (f" {hint}" if hint else ""))

    @classmethod
    def from_response(cls, r: httpx.Response) -> ApiError:
        reason, message = f"http_{r.status_code}", r.text[:500]
        try:
            err = r.json().get("error", {})
            if isinstance(err, dict):
                message = err.get("message", message)
                errs = err.get("errors") or []
                if errs and errs[0].get("reason"):
                    reason = errs[0]["reason"]
                else:
                    for d in err.get("details", []) or []:
                        if d.get("reason"):
                            reason = d["reason"]
                            break
                    else:
                        reason = err.get("status") or reason
        except ValueError:
            pass
        return cls(r.status_code, reason, message)


class YouTube:
    def __init__(self, http: httpx.Client | None = None, api_base: str | None = None,
                 max_retries: int = 8, sleep=time.sleep):
        self.api = (api_base or os.environ.get("YT_SHORTS_API_BASE", "https://www.googleapis.com")).rstrip("/")
        self.http = http or httpx.Client(timeout=httpx.Timeout(120, connect=30))
        self.max_retries = max_retries
        self._sleep = sleep

    # ---- plumbing -------------------------------------------------------------------------------------------

    def _auth(self, force: bool = False) -> dict:
        return {"Authorization": f"Bearer {auth.access_token(force_refresh=force, http=self.http)}"}

    def _request(self, method: str, path: str, *, params=None, json=None, headers=None) -> httpx.Response:
        url = path if path.startswith("http") else self.api + path
        refreshed, tries = False, 0
        while True:
            try:
                r = self.http.request(method, url, params=params, json=json,
                                      headers={**self._auth(refreshed), **(headers or {})})
            except httpx.TransportError:
                if tries >= 3:
                    raise
                tries += 1
                self._sleep(2 ** tries)
                continue
            if r.status_code == 401 and not refreshed:
                refreshed = True
                continue
            if r.status_code in RETRYABLE and tries < 3:
                tries += 1
                self._sleep(2 ** tries)
                continue
            if r.status_code >= 400:
                raise ApiError.from_response(r)
            return r

    def _call(self, method: str, path: str, **kw) -> dict:
        r = self._request(method, path, **kw)
        return r.json() if r.content else {}

    # ---- reads ----------------------------------------------------------------------------------------------

    def my_channel(self) -> dict | None:
        j = self._call("GET", "/youtube/v3/channels",
                       params={"part": "snippet,contentDetails,statistics,status", "mine": "true"})
        items = j.get("items") or []
        return items[0] if items else None

    def videos(self, ids: list[str], parts: str = "snippet,status,contentDetails,processingDetails") -> list[dict]:
        if not ids:
            return []
        j = self._call("GET", "/youtube/v3/videos", params={"part": parts, "id": ",".join(ids)})
        return j.get("items") or []

    def recent_uploads(self, n: int = 10) -> list[dict]:
        ch = self.my_channel()
        if not ch:
            return []
        playlist = ch["contentDetails"]["relatedPlaylists"]["uploads"]
        j = self._call("GET", "/youtube/v3/playlistItems",
                       params={"part": "contentDetails", "playlistId": playlist, "maxResults": max(1, min(n, 50))})
        ids = [i["contentDetails"]["videoId"] for i in j.get("items") or []]
        by_id = {v["id"]: v for v in self.videos(ids, parts="snippet,status,contentDetails")}
        return [by_id[i] for i in ids if i in by_id]

    # ---- writes ---------------------------------------------------------------------------------------------

    def update_video(self, video_id: str, snippet: dict | None = None, status: dict | None = None) -> dict:
        """Change some snippet/status fields. The API replaces whole parts, so unchanged fields are sent back as
        they are (left out, `tags`/`description` would be cleared and `embeddable` reset to false)."""
        cur = self.videos([video_id], parts="snippet,status")
        if not cur:
            raise ApiError(404, "videoNotFound", f"video {video_id} not found")
        v, body, parts = cur[0], {"id": video_id}, []
        if snippet:
            s = {k: v["snippet"][k] for k in ("title", "description", "tags", "categoryId", "defaultLanguage",
                                              "defaultAudioLanguage") if k in v["snippet"]}
            s.update(snippet)
            body["snippet"], parts = s, parts + ["snippet"]
        if status:
            old = v["status"]
            st = {k: old[k] for k in ("privacyStatus", "license", "embeddable", "publicStatsViewable",
                                      "selfDeclaredMadeForKids") if k in old}
            if old.get("publishAt") and "privacyStatus" not in status:
                st["publishAt"] = old["publishAt"]
            st.update(status)
            if st.get("publishAt"):
                if st.get("privacyStatus", "private") != "private":
                    st.pop("publishAt")          # going public/unlisted now cancels the schedule
                else:
                    st["privacyStatus"] = "private"
            body["status"], parts = st, parts + ["status"]
        if not parts:
            return v
        return self._call("PUT", "/youtube/v3/videos", params={"part": ",".join(parts)}, json=body)

    def upload(self, path: str | Path, body: dict, *, notify_subscribers: bool = True, mime: str = "video/*",
               chunk_size: int = CHUNK, on_progress=None) -> dict:
        """Resumable upload: start a session, PUT the file in chunks, resume after errors. Returns the video."""
        path = Path(path)
        size = path.stat().st_size
        if size == 0:
            raise ValueError(f"{path} is empty")
        if chunk_size % (256 * 1024):
            raise ValueError("chunk_size must be a multiple of 256 KiB")
        r = self._request("POST", "/upload/youtube/v3/videos", json=body, params={
            "uploadType": "resumable", "part": ",".join(k for k in ("snippet", "status") if k in body),
            "notifySubscribers": "true" if notify_subscribers else "false",
        }, headers={"X-Upload-Content-Length": str(size), "X-Upload-Content-Type": mime})
        session = r.headers.get("Location")
        if not session:
            raise ApiError(r.status_code, "noUploadSession", "YouTube did not return an upload session URL")

        offset, best, failures, ask_status, force_auth = 0, 0, 0, False, False
        with open(path, "rb") as f:
            while True:
                r = None
                try:
                    hdr = self._auth(force_auth)
                    force_auth = False
                    if ask_status:
                        r = self.http.put(session, content=b"", headers={**hdr, "Content-Range": f"bytes */{size}"})
                    else:
                        f.seek(offset)
                        data = f.read(min(chunk_size, size - offset))
                        r = self.http.put(session, content=data, headers={
                            **hdr, "Content-Type": mime,
                            "Content-Range": f"bytes {offset}-{offset + len(data) - 1}/{size}"})
                except httpx.TransportError:
                    r = None
                if r is not None:
                    if r.status_code in (200, 201):
                        if on_progress:
                            on_progress(size, size)
                        return r.json()
                    if r.status_code == 308:
                        offset, ask_status = _next_offset(r), False
                        if offset > best:
                            best, failures = offset, 0
                        if on_progress:
                            on_progress(offset, size)
                        continue
                    if r.status_code == 404:
                        raise ApiError(404, "uploadSessionExpired",
                                       "the upload session expired before the file finished; upload again")
                    if r.status_code == 401:
                        force_auth = True
                    elif r.status_code not in RETRYABLE:
                        raise ApiError.from_response(r)
                failures += 1
                if failures > self.max_retries:
                    why = f"HTTP {r.status_code}" if r is not None else "network errors"
                    raise ApiError(r.status_code if r is not None else 0, "uploadFailed",
                                   f"gave up after {self.max_retries} retries ({why}) at byte {offset} of {size}")
                wait = _retry_after(r) or min(60.0, 2 ** failures + random.random())
                self._sleep(wait)
                ask_status = True


def _next_offset(r: httpx.Response) -> int:
    m = re.match(r"bytes=(\d+)-(\d+)", r.headers.get("Range", ""))
    return int(m.group(2)) + 1 if m else 0


def _retry_after(r: httpx.Response | None) -> float | None:
    try:
        return float(r.headers["Retry-After"]) if r is not None and "Retry-After" in r.headers else None
    except ValueError:
        return None
