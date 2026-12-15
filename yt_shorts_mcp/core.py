"""The operations behind both the MCP tools and the CLI."""
from __future__ import annotations

import time
from datetime import datetime, timezone

from . import auth, media
from .youtube import YouTube

PRIVACY = ("private", "unlisted", "public")
_client: YouTube | None = None


def yt() -> YouTube:
    global _client
    if _client is None:
        _client = YouTube()
    return _client


# ---- metadata --------------------------------------------------------------------------------------------------

def _no_angle_brackets(field: str, text: str) -> None:
    if "<" in text or ">" in text:
        raise ValueError(f"YouTube rejects '<' and '>' in the {field}; rewrite it without them.")


def tags_length(tags: list[str]) -> int:
    """YouTube's count: each tag, +2 for tags with spaces (quoted), plus one separator between tags."""
    return sum(len(t) + (2 if " " in t else 0) for t in tags) + max(0, len(tags) - 1)


def parse_publish_at(s: str) -> str:
    try:
        dt = datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"publish_at {s!r} is not an ISO 8601 time, e.g. 2026-12-16T09:00:00-05:00")
    if dt.tzinfo is None:
        raise ValueError("publish_at needs a timezone offset, e.g. 2026-12-16T09:00:00-05:00 (US Eastern)")
    if dt <= datetime.now(timezone.utc):
        raise ValueError(f"publish_at {s} is in the past")
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_metadata(title: str, description: str = "", tags: list[str] | None = None, privacy: str = "private",
                   publish_at: str | None = None, category_id: str = "28", made_for_kids: bool = False,
                   contains_synthetic_media: bool = False, add_shorts_hashtag: bool = True,
                   language: str | None = None) -> tuple[dict, list[str]]:
    """The video resource for videos.insert, plus notes about anything changed. Raises ValueError if invalid."""
    notes = []
    title = (title or "").strip()
    if not title:
        raise ValueError("title is required")
    if len(title) > 100:
        raise ValueError(f"title is {len(title)} characters; YouTube allows 100")
    _no_angle_brackets("title", title)
    description = (description or "").strip()
    _no_angle_brackets("description", description)
    if add_shorts_hashtag and "#shorts" not in (title + " " + description).lower():
        description = (description + "\n\n#Shorts").strip()
        notes.append("Added #Shorts to the end of the description.")
    if len(description) > 5000:
        raise ValueError(f"description is {len(description)} characters; YouTube allows 5000")
    tags = [t.strip() for t in (tags or []) if t and t.strip()]
    if tags_length(tags) > 500:
        raise ValueError(f"tags add up to {tags_length(tags)} characters by YouTube's count; the limit is 500")
    if privacy not in PRIVACY:
        raise ValueError(f"privacy must be one of {', '.join(PRIVACY)}")
    status = {"privacyStatus": privacy, "selfDeclaredMadeForKids": bool(made_for_kids),
              "containsSyntheticMedia": bool(contains_synthetic_media)}
    if publish_at:
        if privacy != "private":
            raise ValueError("publish_at schedules a private video to go public at that time, so privacy must be "
                             "'private' (the default) when publish_at is set")
        status["publishAt"] = parse_publish_at(publish_at)
    snippet = {"title": title, "description": description, "categoryId": str(category_id)}
    if tags:
        snippet["tags"] = tags
    if language:
        snippet["defaultLanguage"] = snippet["defaultAudioLanguage"] = language
    return {"snippet": snippet, "status": status}, notes


# ---- summaries -------------------------------------------------------------------------------------------------

def links(video_id: str) -> dict:
    return {"url": f"https://youtube.com/shorts/{video_id}",
            "watch_url": f"https://www.youtube.com/watch?v={video_id}",
            "studio_url": f"https://studio.youtube.com/video/{video_id}/edit"}


def video_summary(v: dict) -> dict:
    sn, st = v.get("snippet", {}), v.get("status", {})
    out = {"video_id": v["id"], "title": sn.get("title"), **links(v["id"]),
           "privacy": st.get("privacyStatus"), "upload_status": st.get("uploadStatus")}
    for key, val in (("publish_at", st.get("publishAt")), ("published_at", sn.get("publishedAt")),
                     ("failure_reason", st.get("failureReason")), ("rejection_reason", st.get("rejectionReason")),
                     ("made_for_kids", st.get("madeForKids")), ("duration", v.get("contentDetails", {}).get("duration")),
                     ("processing", v.get("processingDetails", {}).get("processingStatus")),
                     ("contains_synthetic_media", st.get("containsSyntheticMedia"))):
        if val is not None:
            out[key] = val
    return out


def channel_summary(ch: dict) -> dict:
    sn, stats = ch.get("snippet", {}), ch.get("statistics", {})
    return {"channel_id": ch["id"], "title": sn.get("title"), "handle": sn.get("customUrl"),
            "url": f"https://www.youtube.com/channel/{ch['id']}",
            "subscribers": None if stats.get("hiddenSubscriberCount") else stats.get("subscriberCount"),
            "videos": stats.get("videoCount")}


# ---- operations ------------------------------------------------------------------------------------------------

def channel_info() -> dict:
    ch = yt().my_channel()
    if not ch:
        return {"connected": True, "channel": None,
                "note": "Signed in, but this Google account has no YouTube channel. Reconnect and pick the "
                        "channel (brand account) to upload to."}
    return {"connected": True, "channel": channel_summary(ch)}


def connect(reconnect: bool = False, wait_seconds: float = 20) -> dict:
    """Device-flow sign-in, one step per call (so an agent can relay the code to the user)."""
    if auth.pending_device_flow():
        state = auth.poll_device_flow(wait=wait_seconds)
        if state == "authorized":
            return {"status": "connected", **channel_info()}
        if state == "pending":
            p = auth.pending_device_flow() or {}
            return {"status": "waiting_for_user", "verification_url": p.get("verification_url"),
                    "user_code": p.get("user_code"), "expires_in_s": int(p.get("expires_at", 0) - time.time()),
                    "next": "The user hasn't approved yet. Once they have, call connect_youtube again."}
        if state == "denied":
            return {"status": "denied", "next": "The user declined. Call connect_youtube again to retry."}
        # expired: fall through and start a fresh code
    elif auth.is_connected() and not reconnect:
        return {"status": "connected", **channel_info(),
                "note": "Already connected. Pass reconnect=true to link a different channel."}
    p = auth.start_device_flow()
    return {"status": "waiting_for_user", "verification_url": p["verification_url"], "user_code": p["user_code"],
            "expires_in_s": int(p["expires_at"] - time.time()),
            "next": f"Ask the user to open {p['verification_url']} on any phone or computer, enter the code "
                    f"{p['user_code']}, sign in and choose the channel to upload to. Then call connect_youtube "
                    "again to finish."}


def check_short(path: str) -> dict:
    info = media.probe(path)
    problems, warnings = media.shorts_check(info)
    return {"is_short": not problems, "problems": problems, "warnings": warnings, "file": info}


def upload_short(path: str, title: str, description: str = "", tags: list[str] | None = None,
                 privacy: str = "private", publish_at: str | None = None, category_id: str = "28",
                 made_for_kids: bool = False, contains_synthetic_media: bool = False,
                 notify_subscribers: bool = True, add_shorts_hashtag: bool = True, language: str | None = None,
                 allow_non_short: bool = False, on_progress=None) -> dict:
    body, notes = build_metadata(title, description, tags, privacy, publish_at, category_id, made_for_kids,
                                 contains_synthetic_media, add_shorts_hashtag, language)
    check = check_short(path)
    if check["problems"] and not allow_non_short:
        raise ValueError("This file wouldn't be a Short: " + " ".join(check["problems"]) +
                         " Fix the video, or pass allow_non_short=true to upload it as a regular video.")
    auth.access_token()                       # fail fast with a clear message if not connected
    v = yt().upload(check["file"]["path"], body, notify_subscribers=notify_subscribers,
                    mime=check["file"]["mime_type"], on_progress=on_progress)
    out = video_summary(v)
    out["notes"] = notes + check["warnings"] + check["problems"] + [
        ("YouTube is still processing the video; it can take a few minutes before the link plays. "
         "Check with video_status.")]
    return out


def video_status(video_id: str) -> dict:
    vids = yt().videos([video_id])
    if not vids:
        raise ValueError(f"No video {video_id} on the connected channel (or it was deleted).")
    return video_summary(vids[0])


def update_video(video_id: str, title: str | None = None, description: str | None = None,
                 tags: list[str] | None = None, privacy: str | None = None, publish_at: str | None = None,
                 category_id: str | None = None, made_for_kids: bool | None = None,
                 contains_synthetic_media: bool | None = None) -> dict:
    snippet, status = {}, {}
    if title is not None:
        title = title.strip()
        if not title or len(title) > 100:
            raise ValueError("title must be 1-100 characters")
        _no_angle_brackets("title", title)
        snippet["title"] = title
    if description is not None:
        _no_angle_brackets("description", description)
        if len(description) > 5000:
            raise ValueError("description is over 5000 characters")
        snippet["description"] = description
    if tags is not None:
        tags = [t.strip() for t in tags if t and t.strip()]
        if tags_length(tags) > 500:
            raise ValueError("tags are over YouTube's 500-character limit")
        snippet["tags"] = tags
    if category_id is not None:
        snippet["categoryId"] = str(category_id)
    if privacy is not None:
        if privacy not in PRIVACY:
            raise ValueError(f"privacy must be one of {', '.join(PRIVACY)}")
        status["privacyStatus"] = privacy
    if publish_at is not None:
        if privacy not in (None, "private"):
            raise ValueError("publish_at needs the video to stay private until then; don't also set privacy to "
                             f"{privacy!r}")
        status["publishAt"] = parse_publish_at(publish_at)
        status["privacyStatus"] = "private"
    if made_for_kids is not None:
        status["selfDeclaredMadeForKids"] = made_for_kids
    if contains_synthetic_media is not None:
        status["containsSyntheticMedia"] = contains_synthetic_media
    if not snippet and not status:
        raise ValueError("Nothing to change: pass at least one field.")
    return video_summary(yt().update_video(video_id, snippet or None, status or None))


def list_uploads(max_results: int = 10) -> dict:
    return {"videos": [video_summary(v) for v in yt().recent_uploads(max_results)]}
