"""MCP server (stdio): upload YouTube Shorts and manage them."""
from __future__ import annotations

import logging
import subprocess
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

from . import auth, core
from .youtube import ApiError

logging.getLogger("httpx").setLevel(logging.WARNING)     # its INFO lines would print upload session URLs

mcp = _Server("youtube-shorts", instructions=(
    "Upload vertical videos (up to 3 minutes) to YouTube as Shorts. If no channel is linked yet, call "
    "connect_youtube and relay the URL and code to the user. Before the first upload of a session, call "
    "channel_info and make sure it is the channel the user means. Uploads go up private by default: make a video "
    "unlisted or public, or schedule it, only when the user asked for that. Uploading is visible to the channel's "
    "audience once public, so confirm title and privacy with the user first."))

Privacy = Literal["private", "unlisted", "public"]


async def _run(fn, *args, **kw):
    try:
        return await anyio.to_thread.run_sync(partial(fn, *args, **kw))
    except (ValueError, OSError, subprocess.SubprocessError, auth.AuthError, ApiError) as e:
        raise ToolError(str(e)) from e              # SDK 2.x only shows the model the text of a ToolError
    except httpx.HTTPError as e:
        raise ToolError(f"Network error talking to Google: {e}") from e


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


def main():
    mcp.run()
