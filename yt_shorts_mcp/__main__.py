"""CLI: `youtube-shorts-mcp` with no arguments runs the MCP server on stdio; the subcommands do the same things by
hand (sign in, check a file, upload, look at a video)."""
from __future__ import annotations

import argparse
import json
import sys
import time

from . import auth, core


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


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="youtube-shorts-mcp", description=__doc__)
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
    except Exception as e:  # noqa: BLE001 - a CLI: print the message, not a traceback
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
