"""MCP server (stdio): upload YouTube Shorts and Instagram Reels, and manage them."""
from __future__ import annotations

import logging
import subprocess
import sys
from functools import partial
from typing import Literal

import anyio
import httpx

try:                                    # MCP SDK 2.x
    from mcp.server.mcpserver import MCPServer as _Server
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:                     # 1.x
    from mcp.server.fastmcp import FastMCP as _Server
    from mcp.server.fastmcp.exceptions import ToolError

from mcp.types import ToolAnnotations

from . import auth, core, facebook, igqueue, instagram
from .youtube import ApiError

logging.getLogger("httpx").setLevel(logging.WARNING)     # its INFO lines would print upload session URLs

mcp = _Server("uploading", instructions=(
    "Publish vertical videos as YouTube Shorts and Instagram Reels. "
    "YouTube: if no channel is linked yet, call connect_youtube and relay the URL and code to the user. Before the "
    "first upload of a session, call channel_info and make sure it is the channel the user means. Uploads go up "
    "private by default: make a video unlisted or public, or schedule it, only when the user asked for that. "
    "Instagram: call instagram_account first to see which account is connected. Instagram has no private or draft "
    "state: publish_reel makes the Reel public at once (or at publish_at), so confirm the account, file and caption "
    "with the user before calling it. Facebook: facebook_page shows the Page the same Meta token posts to; "
    "publish_facebook_reel is public at once too, so confirm the Page, file and description first. "
    "Anything you publish is visible to the account's audience."))

Privacy = Literal["private", "unlisted", "public"]


async def _run(fn, *args, **kw):
    try:
        return await anyio.to_thread.run_sync(partial(fn, *args, **kw))
    except (ValueError, OSError, subprocess.SubprocessError, auth.AuthError, ApiError, instagram.IGError) as e:
        raise ToolError(str(e)) from e              # SDK 2.x only shows the model the text of a ToolError
    except httpx.HTTPError as e:
        raise ToolError(f"Network error talking to Google or Meta: {e}") from e


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, openWorldHint=True))
async def connect_youtube(reconnect: bool = False, wait_seconds: int = 20) -> dict:
    """Link a YouTube channel (one-time sign-in through Google, works on a headless server).

    The first call returns a URL and a short code: tell the user to open the URL on any phone or computer, enter
    the code, sign in and pick the channel. Then call this again: it waits up to `wait_seconds` (max 60) for the
    approval and reports the linked channel. If a channel is already linked it just reports it; pass
    reconnect=true to link a different one."""
    return await _run(core.connect, reconnect, max(0, min(wait_seconds, 60)))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def channel_info() -> dict:
    """The linked YouTube channel: name, handle, id, subscriber and video counts."""
    return await _run(core.channel_info)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
async def check_short(path: str) -> dict:
    """Check a local video file without uploading: size, duration, orientation, codecs, and whether YouTube will
    treat it as a Short (vertical or square, at most 180 seconds)."""
    return await _run(core.check_short, path)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False,
                                      openWorldHint=True))
async def upload_short(path: str, title: str, description: str = "", tags: list[str] | None = None,
                       privacy: Privacy = "private", publish_at: str | None = None, category_id: str = "28",
                       made_for_kids: bool = False, contains_synthetic_media: bool = False,
                       notify_subscribers: bool = True, add_shorts_hashtag: bool = True,
                       language: str | None = None, allow_non_short: bool = False) -> dict:
    """Upload a local video file to the linked channel as a YouTube Short. Returns the video id and links.

    - path: the video file on this machine (MP4/MOV/WebM...). It is checked first; a landscape or >180 s video
      is refused unless allow_non_short=true (it would then be a regular video, not a Short).
    - title: at most 100 characters, no '<' or '>'. description: at most 5000 characters, no '<' or '>'.
    - privacy: 'private' (default), 'unlisted' or 'public'. Only go public when the user asked for it.
    - publish_at: schedule it to go public at an ISO 8601 time with offset, e.g. 2026-12-16T09:00:00-05:00.
      The video stays private until then (leave privacy as 'private').
    - category_id: 28 Science & Technology (default), 27 Education, 24 Entertainment, 22 People & Blogs.
    - made_for_kids: the COPPA "made for kids" declaration.
    - contains_synthetic_media: YouTube's altered/synthetic content disclosure. Set true when realistic-looking
      content was generated or altered (AI or photoreal 3D) so a viewer could mistake it for real footage of
      real people, places or events.
    - add_shorts_hashtag: append #Shorts to the description if neither title nor description has it.
    - language: e.g. 'en'; sets the title/description language and the audio language.
    YouTube keeps processing the video for a few minutes after this returns; use video_status to follow it."""
    return await _run(core.upload_short, path, title, description, tags, privacy, publish_at, category_id,
                      made_for_kids, contains_synthetic_media, notify_subscribers, add_shorts_hashtag, language,
                      allow_non_short)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def video_status(video_id: str) -> dict:
    """Upload and processing status of a video on the linked channel: privacy, scheduled time, whether YouTube
    finished processing it or rejected it (and why), duration and links."""
    return await _run(core.video_status, video_id)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True,
                                      openWorldHint=True))
async def update_video(video_id: str, title: str | None = None, description: str | None = None,
                       tags: list[str] | None = None, privacy: Privacy | None = None,
                       publish_at: str | None = None, category_id: str | None = None,
                       made_for_kids: bool | None = None, contains_synthetic_media: bool | None = None) -> dict:
    """Change an uploaded video. Only the fields you pass change; everything else is kept.

    Use it to publish after review (privacy='public'), to schedule (publish_at, ISO 8601 with offset; the video
    stays private until then), or to fix the title, description or tags. Setting privacy to public or unlisted
    cancels a schedule. Only make a video public when the user asked for it."""
    return await _run(core.update_video, video_id, title, description, tags, privacy, publish_at, category_id,
                      made_for_kids, contains_synthetic_media)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def list_uploads(max_results: int = 10) -> dict:
    """The channel's most recent uploads (newest first, up to 50) with privacy and processing status."""
    return await _run(core.list_uploads, max_results)


# ---- Instagram ---------------------------------------------------------------------------------------------------

@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def instagram_account() -> dict:
    """The connected Instagram account: username, followers, posts, how uploads reach Meta, token expiry, and how
    many of the account's API posts per 24 hours are used. Says how to connect one if none is."""
    return await _run(instagram.account_info)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
async def check_reel(path: str) -> dict:
    """Check a local video file against Instagram's Reel limits without uploading: MP4/MOV, H.264/HEVC, AAC
    audio, 23-60 fps, at most 1920 px wide, 3 s to 15 min, at most 300 MB (9:16 recommended)."""
    return await _run(instagram.check_reel, path)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False,
                                      openWorldHint=True))
async def publish_reel(path: str, caption: str = "", publish_at: str | None = None, trial: bool = True,
                       trial_graduation: Literal["manual", "auto"] = "manual", share_to_feed: bool | None = None,
                       thumb_offset_s: float | None = None, audio_name: str | None = None,
                       collaborators: list[str] | None = None, ai_generated: bool = False,
                       video_url: str | None = None) -> dict:
    """Publish a local video to the connected Instagram account as a Reel, by default as a TRIAL reel. PUBLIC:
    Instagram has no private or draft mode, so only call this once the user has OK'd the account, file and caption.

    - path: the video on this machine. It's checked first (see check_reel) and uploaded byte for byte (no
      re-encode; at most a lossless remux to put the MP4 index first). Instagram then processes it, usually in
      under 2 minutes, before it is published.
    - caption: at most 2200 characters, 30 hashtags, 20 @mentions.
    - trial (default true): a trial reel, shown to non-followers first. trial_graduation "manual" (default) keeps
      it a trial until the user shares it to followers in the Instagram app; "auto" lets Instagram share it to
      followers if it performs well. trial=false posts a normal Reel to followers right away.
    - publish_at: publish later, at an ISO 8601 time with offset (e.g. 2026-12-16T18:00:00-05:00), at most 23 hours
      ahead. The video is uploaded and processed now; a background worker publishes it on time. See
      scheduled_reels / cancel_scheduled_reel.
    - share_to_feed: also show it in the profile grid (normal reels default to yes; not sent for trials unless set).
    - thumb_offset_s: second of the video to use as the cover (default: first frame).
    - audio_name: name for the original audio (can only be set once). collaborators: up to 3 usernames to invite.
    - ai_generated: set Instagram's "AI info" label.
    - video_url: a public URL Meta should fetch instead of this machine sending the file.
    Returns the post's URL (or the scheduled job) and the settings that were sent."""
    return await _run(igqueue.publish_reel, path, caption, publish_at, video_url=video_url, trial=trial,
                      trial_graduation=trial_graduation, share_to_feed=share_to_feed, thumb_offset_s=thumb_offset_s,
                      audio_name=audio_name, collaborators=collaborators, ai_generated=ai_generated)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
async def scheduled_reels(include_finished: bool = False) -> dict:
    """Reels waiting to be published at a set time (and, with include_finished, ones already published, failed or
    cancelled, with their results)."""
    return {"jobs": await _run(igqueue.list_jobs, include_finished), "worker_running": igqueue.worker_running()}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
async def cancel_scheduled_reel(job_id: str) -> dict:
    """Cancel a scheduled Reel before it is published (nothing is posted)."""
    return await _run(igqueue.cancel, job_id)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def list_instagram_posts(max_results: int = 10) -> dict:
    """The connected account's latest posts (newest first, up to 50): type, URL, time, likes, comments."""
    return await _run(instagram.recent_posts, max_results)


# ---- Facebook Page -------------------------------------------------------------------------------------------------

@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def facebook_page(page: str | None = None) -> dict:
    """The Facebook Page the saved Meta (Facebook Login) token posts to: id, name, URL, followers, and any
    permissions still missing for posting Reels. page: a Page id or name, if the token manages several."""
    return await _run(facebook.page_info, page)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False,
                                      openWorldHint=True))
async def publish_facebook_reel(path: str, description: str = "", page: str | None = None,
                                title: str | None = None) -> dict:
    """Publish a local video as a Reel on the Facebook Page (the one linked to the Instagram account, or `page`).
    PUBLIC at once: Page Reels have no private mode, so only call this once the user has OK'd the Page, file and
    description. The file must suit a Reel (vertical, 3-90 s); it's uploaded byte for byte. Waits for Facebook to
    finish processing (usually a minute or two) and returns the Reel's URL."""
    return await _run(facebook.publish_reel, path, description, page, title)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def facebook_reel_status(video_id: str) -> dict:
    """Processing and publishing status of a Facebook Page Reel."""
    return await _run(facebook.reel_status, video_id)


def main():
    try:
        igqueue.ensure_worker()          # pick up scheduled Reels left over from before a restart
    except Exception as e:  # noqa: BLE001 - never keep the server from starting
        print(f"couldn't start the Instagram scheduler: {e}", file=sys.stderr)
    mcp.run()
