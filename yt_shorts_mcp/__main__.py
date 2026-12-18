"""CLI: `uploading-mcp` (or `youtube-shorts-mcp`) with no arguments runs the MCP server on stdio; the subcommands
do the same things by hand. YouTube: connect, whoami, check, upload, status, list, logout. Instagram: the ig-*
commands."""
from __future__ import annotations

import argparse
import getpass
import json
import sys
import time
from pathlib import Path

from . import auth, core, facebook, igqueue, instagram


def _print(obj) -> None:
    print(json.dumps(obj, indent=1, ensure_ascii=False))


def cmd_connect(a) -> int:
    if auth.is_connected() and not a.reconnect and not auth.pending_device_flow():
        _print(core.channel_info())
        print("Already connected. Use --reconnect to link a different channel.", file=sys.stderr)
        return 0
    p = auth.pending_device_flow() or auth.start_device_flow()
    print(f"\n  Open  {p['verification_url']}  on any phone or computer\n  enter {p['user_code']}\n"
          "  then sign in and pick the channel to upload to.\n\nWaiting for approval (Ctrl-C to stop)...",
          file=sys.stderr)
    while True:
        state = auth.poll_device_flow(wait=30)
        if state == "authorized":
            _print(core.channel_info())
            return 0
        if state in ("denied", "expired", "none"):
            print(f"Sign-in {state}. Run connect again.", file=sys.stderr)
            return 1


def cmd_upload(a) -> int:
    last = [0.0]

    def progress(done, total):
        if time.time() - last[0] > 1 or done == total:
            last[0] = time.time()
            print(f"\r  uploading {done / total:6.1%}  ({done // 1048576}/{total // 1048576} MiB)",
                  end="" if done < total else "\n", file=sys.stderr)

    _print(core.upload_short(
        a.file, a.title, a.description, [t for t in (a.tags or "").split(",") if t.strip()], a.privacy,
        a.publish_at, a.category, a.made_for_kids, a.synthetic, not a.no_notify, not a.no_hashtag, a.language,
        a.allow_non_short, on_progress=progress))
    return 0


def cmd_ig_connect(a) -> int:
    if a.token_file:
        token = Path(a.token_file).expanduser().read_text().strip()
    elif not sys.stdin.isatty():
        token = sys.stdin.read().strip()
    else:
        token = getpass.getpass("Instagram access token (input hidden): ").strip()
    _print(instagram.connect(token, a.username, ig_user_id=a.ig_user_id, kind=a.kind))
    return 0


def cmd_ig_publish(a) -> int:
    caption = Path(a.caption_file).expanduser().read_text().strip() if a.caption_file else (a.caption or "")
    print("Uploading and waiting for Instagram to process the video (usually under 2 minutes)...", file=sys.stderr)
    feed = True if a.feed else (False if a.reels_only else None)
    _print(igqueue.publish_reel(
        a.file, caption, a.publish_at, video_url=a.video_url, method=a.method, trial=not a.not_trial,
        trial_graduation="auto" if a.auto_graduate else "manual", share_to_feed=feed, thumb_offset_s=a.cover_at,
        audio_name=a.audio_name, collaborators=a.collab, ai_generated=a.ai_generated))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="uploading-mcp", description=__doc__)
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("serve", help="run the MCP server on stdio (the default)")
    c = sub.add_parser("connect", help="link a YouTube channel (device sign-in)")
    c.add_argument("--reconnect", action="store_true", help="link a different channel")
    sub.add_parser("whoami", help="show the linked channel")
    sub.add_parser("logout", help="revoke and delete the saved sign-in")
    k = sub.add_parser("check", help="check whether a file qualifies as a Short")
    k.add_argument("file")
    u = sub.add_parser("upload", help="upload a Short")
    u.add_argument("file")
    u.add_argument("--title", required=True)
    u.add_argument("--description", default="")
    u.add_argument("--tags", help="comma-separated")
    u.add_argument("--privacy", choices=core.PRIVACY, default="private")
    u.add_argument("--publish-at", help="ISO 8601 with offset, e.g. 2026-12-16T09:00:00-05:00")
    u.add_argument("--category", default="28")
    u.add_argument("--language")
    u.add_argument("--made-for-kids", action="store_true")
    u.add_argument("--synthetic", action="store_true", help="disclose realistic altered/synthetic content")
    u.add_argument("--no-notify", action="store_true", help="don't notify subscribers")
    u.add_argument("--no-hashtag", action="store_true", help="don't append #Shorts")
    u.add_argument("--allow-non-short", action="store_true")
    s = sub.add_parser("status", help="status of an uploaded video")
    s.add_argument("video_id")
    lst = sub.add_parser("list", help="recent uploads")
    lst.add_argument("-n", type=int, default=10)

    ic = sub.add_parser("ig-connect", help="save an Instagram/Meta access token (read from stdin, a file or a prompt)")
    ic.add_argument("--token-file")
    ic.add_argument("--username", help="which account, if the token can post to several (Facebook Login tokens)")
    ic.add_argument("--ig-user-id", help="the Instagram account's ID (for Unified login / system user tokens)")
    ic.add_argument("--kind", choices=("instagram", "facebook"),
                    help="token kind if it can't be told from its prefix (facebook = graph.facebook.com)")
    sub.add_parser("ig-whoami", help="show the connected Instagram account and publishing quota")
    sub.add_parser("ig-logout", help="delete the saved Instagram token")
    ik = sub.add_parser("ig-check", help="check a file against Instagram's Reel limits")
    ik.add_argument("file")
    ip = sub.add_parser("ig-publish", help="publish a (trial) Reel now, or at --publish-at (PUBLIC: no private mode)")
    ip.add_argument("file")
    ip.add_argument("--caption")
    ip.add_argument("--caption-file", help="read the caption from a text file, as is")
    ip.add_argument("--publish-at", help="ISO 8601 with offset, at most 23 h ahead, e.g. 2026-12-16T18:00:00-05:00")
    ip.add_argument("--not-trial", action="store_true", help="a normal Reel for followers (default: trial reel)")
    ip.add_argument("--auto-graduate", action="store_true",
                    help="let Instagram share the trial to followers if it does well (default: manual)")
    ip.add_argument("--feed", action="store_true", help="also show it in the profile grid")
    ip.add_argument("--reels-only", action="store_true", help="don't show it in the profile grid")
    ip.add_argument("--cover-at", type=float, help="second of the video to use as the cover")
    ip.add_argument("--audio-name")
    ip.add_argument("--collab", action="append", help="collaborator username (up to 3; repeat the flag)")
    ip.add_argument("--ai-generated", action="store_true", help="set Instagram's AI info label")
    ip.add_argument("--video-url", help="a public URL Meta should fetch instead")
    ip.add_argument("--method", choices=("auto", "upload", "serve"), default="auto")
    isch = sub.add_parser("ig-scheduled", help="Reels waiting to be published")
    isch.add_argument("--all", action="store_true", help="include published, failed and cancelled ones")
    ica = sub.add_parser("ig-cancel", help="cancel a scheduled Reel")
    ica.add_argument("job_id")
    ist = sub.add_parser("ig-status", help="processing status of a prepared Reel (container id)")
    ist.add_argument("container_id")
    ipo = sub.add_parser("ig-posts", help="the account's latest posts")
    ipo.add_argument("-n", type=int, default=10)
    sub.add_parser("ig-worker", help="publish scheduled Reels when due (started automatically)")
    fw = sub.add_parser("fb-whoami", help="show the Facebook Page the Meta token posts to")
    fw.add_argument("--page", help="Page id or name")
    fp = sub.add_parser("fb-publish", help="publish a Reel on the Facebook Page (PUBLIC: no private mode)")
    fp.add_argument("file")
    fp.add_argument("--description", default="")
    fp.add_argument("--description-file", help="read the description from this file")
    fp.add_argument("--page", help="Page id or name")
    fs = sub.add_parser("fb-status", help="status of a Facebook Page Reel")
    fs.add_argument("video_id")
    a = ap.parse_args(argv)

    if a.cmd in (None, "serve"):
        from .server import main as serve
        serve()
        return 0
    try:
        if a.cmd == "connect":
            return cmd_connect(a)
        if a.cmd == "upload":
            return cmd_upload(a)
        if a.cmd == "whoami":
            _print(core.channel_info())
        elif a.cmd == "logout":
            print("Signed out." if auth.disconnect() else "Nothing to sign out of.")
        elif a.cmd == "check":
            _print(core.check_short(a.file))
        elif a.cmd == "status":
            _print(core.video_status(a.video_id))
        elif a.cmd == "list":
            _print(core.list_uploads(a.n))
        elif a.cmd == "ig-connect":
            return cmd_ig_connect(a)
        elif a.cmd == "ig-publish":
            return cmd_ig_publish(a)
        elif a.cmd == "ig-whoami":
            _print(instagram.account_info())
        elif a.cmd == "ig-logout":
            print("Instagram token deleted." if instagram.disconnect() else "No Instagram token was saved.")
        elif a.cmd == "ig-check":
            _print(instagram.check_reel(a.file))
        elif a.cmd == "ig-scheduled":
            _print({"jobs": igqueue.list_jobs(a.all), "worker_running": igqueue.worker_running()})
        elif a.cmd == "ig-cancel":
            _print(igqueue.cancel(a.job_id))
        elif a.cmd == "ig-status":
            _print(instagram.graph().container_status(a.container_id))
        elif a.cmd == "ig-posts":
            _print(instagram.recent_posts(a.n))
        elif a.cmd == "ig-worker":
            return igqueue.run_worker()
        elif a.cmd == "fb-whoami":
            _print(facebook.page_info(a.page))
        elif a.cmd == "fb-publish":
            desc = Path(a.description_file).read_text().strip() if a.description_file else a.description
            _print(facebook.publish_reel(a.file, desc, a.page))
        elif a.cmd == "fb-status":
            _print(facebook.reel_status(a.video_id))
    except Exception as e:  # noqa: BLE001 - a CLI: print the message, not a traceback
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
