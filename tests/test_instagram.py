import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from mock_meta import IG_USER, PAGE, MetaMock

from yt_shorts_mcp import auth, facebook, igqueue, instagram

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg/ffprobe")


def make_video(path: Path, w: int, h: int, seconds: float, faststart: bool = True) -> Path:
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s={w}x{h}:r=30:d={seconds}",
                    "-f", "lavfi", "-i", f"sine=d={seconds}", "-c:v", "libx264", "-b:v", "3M", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-ar", "48000", "-shortest", *(["-movflags", "+faststart"] if faststart else []),
                    str(path)], check=True)
    return path


@pytest.fixture(scope="session")
def reels(tmp_path_factory):
    d = tmp_path_factory.mktemp("reels")
    return {"vertical": make_video(d / "reel.mp4", 1080, 1920, 4),
            "short": make_video(d / "short.mp4", 1080, 1920, 2),
            "landscape": make_video(d / "wide.mp4", 1920, 1080, 4),
            "moov_last": make_video(d / "late_index.mp4", 1080, 1920, 4, faststart=False)}


@pytest.fixture
def meta(tmp_path, monkeypatch):
    m = MetaMock()
    monkeypatch.setenv("YT_SHORTS_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("YT_SHORTS_IG_GRAPH_BASE", m.base)
    monkeypatch.setenv("YT_SHORTS_FB_GRAPH_BASE", m.base)
    monkeypatch.setenv("YT_SHORTS_IG_SERVE_PORT", "0")
    monkeypatch.setenv("YT_SHORTS_IG_PUBLIC_HOST", "127.0.0.1")
    monkeypatch.setattr(instagram, "POLL_WAITS", [0.05] * 60)
    monkeypatch.setattr(facebook, "POLL_WAITS", [0.05] * 60)
    instagram._graph = instagram.Graph(sleep=lambda s: time.sleep(min(s, 0.05)))
    yield m
    instagram._graph = None
    m.close()


def soon(**kw) -> str:
    return (datetime.now(timezone(timedelta(hours=-5))) + timedelta(**kw)).isoformat(timespec="seconds")


# ---- checks ------------------------------------------------------------------------------------------------------

def test_token_kind():
    assert instagram.token_kind(" IGAAxyz ") == "instagram"
    assert instagram.token_kind("EAAxyz") == "facebook"
    with pytest.raises(instagram.IGError, match="doesn't look like"):
        instagram.token_kind("ya29.google")


def test_reel_check(reels, tmp_path):
    ok = instagram.check_reel(str(reels["vertical"]))
    assert ok["ok"] and not ok["warnings"], ok
    assert ok["file"]["audio_sample_rate"] == 48000
    short = instagram.check_reel(str(reels["short"]))
    assert not short["ok"] and "3 s to 15 min" in short["problems"][0]
    wide = instagram.check_reel(str(reels["landscape"]))
    assert wide["ok"] and "9:16" in wide["warnings"][0]
    junk = tmp_path / "notes.mp4"
    junk.write_text("not a video")
    assert not instagram.check_reel(str(junk))["ok"]


def test_caption_limits():
    assert instagram.check_caption("hi #a #b @c mail me at a@b.com") == []
    assert "hashtags" in instagram.check_caption(" ".join(f"#t{i}" for i in range(31)))[0]
    assert "tags 21" in instagram.check_caption(" ".join(f"@u{i}" for i in range(21)))[0]
    assert "2201 characters" in instagram.check_caption("x" * 2201)[0]


# ---- connecting ---------------------------------------------------------------------------------------------------

def test_not_connected(meta):
    with pytest.raises(instagram.IGNotConnected, match="ig-connect"):
        instagram.account_info()


def test_connect_instagram_token(meta):
    res = instagram.connect("IGAAgood")
    assert res["user_id"] == IG_USER and res["username"] == "projects.hackclub" and res["kind"] == "instagram"
    assert "access_token" not in res
    p = auth.home() / "ig_token.json"
    assert oct(p.stat().st_mode & 0o777) == "0o600"
    info = instagram.account_info()
    assert info["followers"] == 1234 and info["publishing_limit"] == {"used": 0, "limit": 50, "window_hours": 24}
    assert info["upload_method"].startswith("served") and 59 < info["token_expires_in_days"] <= 60
    with pytest.raises(instagram.IGError, match="not @someoneelse"):
        instagram.connect("IGAAgood", username="someoneelse")
    with pytest.raises(instagram.IGApiError, match="190"):
        instagram.connect("IGAAbad")


def test_connect_facebook_token(meta):
    res = instagram.connect("EAAgood")
    assert res["kind"] == "facebook" and res["user_id"] == IG_USER and res["page"] == "Hack Club Projects"
    meta.pages.append({"name": "Other", "instagram_business_account": {"id": "999", "username": "other"}})
    with pytest.raises(instagram.IGError, match="several.*@projects.hackclub, @other"):
        instagram.connect("EAAgood")
    assert instagram.connect("EAAgood", username="@other")["user_id"] == "999"
    meta.pages = []
    with pytest.raises(instagram.IGError, match="No Instagram professional account"):
        instagram.connect("EAAgood")


def test_facebook_token_expiry_is_recorded(meta):
    assert instagram.connect("EAAgood")["expires_at"] is None          # Meta says it never expires
    soon = time.time() + 5 * 86400
    meta.fb_token_expires_at = int(soon)
    assert instagram.connect("EAAgood")["expires_at"] == int(soon)
    info = instagram.account_info()
    assert 4.9 < info["token_expires_in_days"] <= 5 and "expires soon" in info["warning"]
    meta.fb_token_expires_at = int(time.time() - 1)
    instagram.connect("EAAgood")
    with pytest.raises(instagram.IGNotConnected, match="expired"):
        instagram.account_info()


def test_data_access_expiry_is_reported(meta):
    instagram.connect("EAAgood")
    info = instagram.account_info()
    assert info["token_expires_on"] == "never"
    assert "data_access_expires_on" not in info and "warning" not in info      # no 90-day limit
    meta.fb_data_access_expires_at = int(time.time() + 80 * 86400)
    info = instagram.account_info()
    assert 79.9 < info["data_access_expires_in_days"] <= 80 and "warning" not in info
    meta.fb_data_access_expires_at = int(time.time() + 5 * 86400)
    assert "ends soon" in instagram.account_info()["warning"]
    meta.fb_data_access_expires_at = int(time.time() - 60)
    assert "has ended" in instagram.account_info()["warning"]


def test_token_refresh(meta):
    instagram.connect("IGAAgood")
    p = auth.home() / "ig_token.json"
    t = json.loads(p.read_text())
    t["refreshed_at"] -= 8 * 86400
    p.write_text(json.dumps(t))
    instagram.account_info()
    t = json.loads(p.read_text())
    assert meta.refreshes == 1 and t["access_token"] == "IGAArefreshed1"
    instagram.account_info()
    assert meta.refreshes == 1                  # not again within a week


def test_revoked_token(meta):
    instagram.connect("IGAAgood")
    del meta.tokens["IGAAgood"]
    with pytest.raises(instagram.IGApiError, match="190.*ig-connect"):
        instagram.account_info()


# ---- publishing ---------------------------------------------------------------------------------------------------

def test_publish_by_serving_the_file(meta, reels):
    instagram.connect("IGAAgood")
    res = igqueue.publish_reel(str(reels["vertical"]), "How AirDrop works #hackclub", share_to_feed=False,
                               thumb_offset_s=1.5, audio_name="Original", collaborators=["@hackclub"],
                               ai_generated=True)
    assert res["status"] == "published" and res["url"].startswith("https://www.instagram.com/reel/")
    (_, c), = meta.containers.items()
    assert c["bytes"] == reels["vertical"].read_bytes() and c["range_status"] == 206
    p = c["params"]
    assert p["caption"] == "How AirDrop works #hackclub" and p["share_to_feed"] == "false"
    assert json.loads(p["trial_params"]) == {"graduation_strategy": "MANUAL"}       # trial by default
    assert p["thumb_offset"] == "1500" and p["audio_name"] == "Original"
    assert json.loads(p["collaborators"]) == ["hackclub"] and p["is_ai_generated"] == "true"
    url = meta.fetch_log[0]
    assert url.startswith("http://127.0.0.1:") and "/reel.mp4" in url and len(url.split("/")[3]) >= 30
    port = int(url.split(":")[2].split("/")[0])
    with pytest.raises(OSError):                  # the temporary server is gone again
        socket.create_connection(("127.0.0.1", port), timeout=1)


def test_publish_by_direct_upload(meta, reels):
    instagram.connect("EAAgood")
    res = igqueue.publish_reel(str(reels["vertical"]), "Direct", trial=False)
    assert res["status"] == "published" and res["method"] == "upload"
    (cid, c), = meta.containers.items()
    assert c["params"]["upload_type"] == "resumable" and c["bytes"] == reels["vertical"].read_bytes()
    assert f"UPLOAD {cid}" in meta.calls and not meta.fetch_log


def test_trial_reels_are_served_even_with_facebook_token(meta, reels):
    instagram.connect("EAAgood")
    res = igqueue.publish_reel(str(reels["vertical"]), "Trial")
    assert res["status"] == "published" and res["method"] == "serve"
    (cid, c), = meta.containers.items()
    assert "upload_type" not in c["params"] and c["bytes"] == reels["vertical"].read_bytes()
    assert f"UPLOAD {cid}" not in meta.calls and len(meta.fetch_log) == 1
    assert "share_to_feed" not in c["params"] and "thumb_offset" not in c["params"]   # trials: left to Instagram
    assert res["settings"]["trial_params"] == '{"graduation_strategy": "MANUAL"}'
    with pytest.raises(ValueError, match="trial reels"):
        igqueue.publish_reel(str(reels["vertical"]), "x", method="upload")


def test_trial_options(meta, reels):
    instagram.connect("EAAgood")
    igqueue.publish_reel(str(reels["vertical"]), "normal", trial=False)
    igqueue.publish_reel(str(reels["vertical"]), "auto", trial_graduation="auto")
    normal, auto = [c["params"] for c in meta.containers.values()]
    assert "trial_params" not in normal and normal["share_to_feed"] == "true"
    assert json.loads(auto["trial_params"]) == {"graduation_strategy": "SS_PERFORMANCE"}
    with pytest.raises(ValueError, match="manual' or 'auto"):
        igqueue.publish_reel(str(reels["vertical"]), "x", trial_graduation="sometimes")


def test_index_moved_to_front_losslessly(meta, reels):
    from yt_shorts_mcp import media
    src = reels["moov_last"]
    before = src.read_bytes()
    assert media.needs_faststart(src) and not media.needs_faststart(reels["vertical"])
    instagram.connect("EAAgood")
    res = igqueue.publish_reel(str(src), "late index")
    assert any("moov" in w for w in res["warnings"])
    sent = next(iter(meta.containers.values()))["bytes"]
    assert src.read_bytes() == before                         # the original is untouched
    tmp = src.with_name("sent.mp4")
    tmp.write_bytes(sent)
    assert media.top_level_boxes(tmp)[:2] == ["ftyp", "moov"]
    def frame_hashes(p):
        return subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                               "packet=data_hash", "-show_data_hash", "md5", "-of", "csv=p=0", str(p)],
                              capture_output=True, text=True, check=True).stdout
    assert frame_hashes(tmp) == frame_hashes(src)             # same compressed frames, bit for bit


def test_connect_unified_token_by_instagram_id(meta):
    meta.pages = []
    with pytest.raises(instagram.IGError, match="--ig-user-id"):
        instagram.connect("EAAgood")
    res = instagram.connect("EAAgood", ig_user_id=IG_USER)
    assert res["user_id"] == IG_USER and res["username"] == "projects.hackclub" and res["kind"] == "facebook"
    with pytest.raises(instagram.IGError, match="not @other"):
        instagram.connect("EAAgood", ig_user_id=IG_USER, username="other")


def test_direct_upload_needs_facebook_token(meta, reels):
    instagram.connect("IGAAgood")
    with pytest.raises(instagram.IGError, match="Facebook Login token"):
        igqueue.publish_reel(str(reels["vertical"]), "x", method="upload", trial=False)


def test_publish_from_a_given_url(meta, reels):
    instagram.connect("IGAAgood")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler,
                                                        directory=str(reels["vertical"].parent)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_port}/reel.mp4"
        res = igqueue.publish_reel(str(reels["vertical"]), "From URL", video_url=url)
    finally:
        srv.shutdown()
    assert res["status"] == "published" and meta.fetch_log == [url]


def test_refuses_bad_files_and_captions_before_uploading(meta, reels):
    instagram.connect("IGAAgood")
    with pytest.raises(ValueError, match="won't take this file"):
        igqueue.publish_reel(str(reels["short"]), "x")
    with pytest.raises(ValueError, match="hashtags"):
        igqueue.publish_reel(str(reels["vertical"]), " ".join(f"#t{i}" for i in range(31)))
    assert not meta.containers


def test_processing_error(meta, reels):
    instagram.connect("EAAgood")
    meta.fail_processing = True
    with pytest.raises(instagram.IGError, match="couldn't process.*ERROR.*2207026"):
        igqueue.publish_reel(str(reels["vertical"]), "x")
    assert not meta.media


def test_unreachable_served_file(meta, reels, monkeypatch):
    instagram.connect("IGAAgood")
    monkeypatch.setenv("YT_SHORTS_IG_BIND", "127.0.0.1")
    monkeypatch.setenv("YT_SHORTS_IG_PUBLIC_HOST", "127.0.0.9")      # a URL Meta "can't reach" (refused)
    with pytest.raises(instagram.IGError, match="2207052"):
        igqueue.publish_reel(str(reels["vertical"]), "x")


def test_publishing_limit(meta, reels):
    instagram.connect("EAAgood")
    meta.publish_limit = 0
    with pytest.raises(instagram.IGApiError, match="2207042.*publishing limit"):
        igqueue.publish_reel(str(reels["vertical"]), "x")


def test_recent_posts(meta, reels):
    instagram.connect("EAAgood")
    a = igqueue.publish_reel(str(reels["vertical"]), "first")["media_id"]
    b = igqueue.publish_reel(str(reels["vertical"]), "second")["media_id"]
    posts = instagram.recent_posts(5)["posts"]
    assert [p["media_id"] for p in posts] == [b, a] and posts[0]["caption"] == "second"


# ---- scheduling -----------------------------------------------------------------------------------------------------

def test_schedule_then_publish_when_due(meta, reels, monkeypatch):
    instagram.connect("EAAgood")
    monkeypatch.setattr(igqueue, "ensure_worker", lambda: "test")
    job = igqueue.publish_reel(str(reels["vertical"]), "later", soon(hours=2))
    assert job["status"] == "scheduled" and job["publish_at"].endswith("Z") and job["account"] == "projects.hackclub"
    assert "container_id" not in job and not meta.media
    (_, c), = meta.containers.items()
    assert c["state"] == "ready"                 # uploaded and processed now; only the publish waits
    assert igqueue.run_due() == [] and not meta.media
    done = igqueue.run_due(now=time.time() + 3 * 3600)
    assert done[0]["status"] == "published" and done[0]["result"]["url"].startswith("https://www.instagram.com/")
    assert igqueue.list_jobs() == [] and igqueue.list_jobs(True)[0]["status"] == "published"
    assert igqueue.next_due() is None


def test_schedule_limits(meta, reels):
    instagram.connect("EAAgood")
    with pytest.raises(ValueError, match="23 hours"):
        igqueue.publish_reel(str(reels["vertical"]), "x", soon(hours=24))
    with pytest.raises(ValueError, match="past"):
        igqueue.publish_reel(str(reels["vertical"]), "x", soon(minutes=-5))
    with pytest.raises(ValueError, match="timezone"):
        igqueue.publish_reel(str(reels["vertical"]), "x", "2099-01-01T09:00:00")
    assert not meta.containers


def test_cancel(meta, reels, monkeypatch):
    instagram.connect("EAAgood")
    monkeypatch.setattr(igqueue, "ensure_worker", lambda: "test")
    job = igqueue.publish_reel(str(reels["vertical"]), "nope", soon(hours=1))
    assert igqueue.cancel(job["id"])["status"] == "cancelled"
    with pytest.raises(ValueError, match="already cancelled"):
        igqueue.cancel(job["id"])
    assert igqueue.run_due(now=time.time() + 7200) == [] and not meta.media


def test_failed_publish_is_recorded(meta, reels, monkeypatch):
    instagram.connect("EAAgood")
    monkeypatch.setattr(igqueue, "ensure_worker", lambda: "test")
    igqueue.publish_reel(str(reels["vertical"]), "x", soon(hours=1))
    meta.publish_limit = 0
    done = igqueue.run_due(now=time.time() + 7200)
    assert done[0]["status"] == "failed" and "2207042" in done[0]["error"]


def test_detached_worker_publishes_on_time(meta, reels):
    instagram.connect("EAAgood")
    job = igqueue.publish_reel(str(reels["vertical"]), "on time", soon(seconds=4))
    assert job["worker"] == "started"
    deadline = time.time() + 30
    while time.time() < deadline:
        jobs = igqueue.list_jobs(True)
        if jobs[0]["status"] not in ("scheduled", "publishing"):     # "publishing" is the brief in-between
            break
        time.sleep(0.5)
    assert jobs[0]["status"] == "published", (jobs, (auth.home() / "ig_worker.log").read_text())
    published = datetime.fromisoformat(jobs[0]["finished_at"].replace("Z", "+00:00"))
    due = datetime.fromisoformat(jobs[0]["publish_at"].replace("Z", "+00:00"))
    assert timedelta(0) <= published - due < timedelta(seconds=5)
    deadline = time.time() + 10                  # and it exits once nothing is left
    while igqueue.worker_running() and time.time() < deadline:
        time.sleep(0.2)
    assert not igqueue.worker_running()


# ---- over MCP -----------------------------------------------------------------------------------------------------

def test_mcp_stdio_instagram(meta, reels):
    instagram.connect("EAAgood")
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    params = StdioServerParameters(command=sys.executable, args=["-m", "yt_shorts_mcp"], env={**os.environ})

    def text(res):
        return res.content[0].text

    def is_error(res):
        return getattr(res, "is_error", None) or getattr(res, "isError", False)

    async def run():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            names = {t.name for t in (await s.list_tools()).tools}
            assert {"instagram_account", "check_reel", "publish_reel", "scheduled_reels", "cancel_scheduled_reel",
                    "list_instagram_posts"} <= names
            acct = await s.call_tool("instagram_account", {})
            assert "projects.hackclub" in text(acct)
            pub = await s.call_tool("publish_reel", {"path": str(reels["vertical"]), "caption": "over MCP"})
            assert not is_error(pub) and "instagram.com/reel/" in text(pub), text(pub)
            bad = await s.call_tool("publish_reel", {"path": str(reels["short"]), "caption": "x"})
            assert is_error(bad) and "3 s to 15 min" in text(bad)

    asyncio.run(run())


# ---- Facebook Page Reels -------------------------------------------------------------------------------------------

def test_facebook_page_reel(meta, reels):
    instagram.connect("EAAgood")
    info = facebook.page_info()
    assert info["page_id"] == PAGE and info["can_post"] and info["missing_permissions"] == []
    res = facebook.publish_reel(str(reels["vertical"]), "Hello Page")
    (vid, r), = meta.fb_reels.items()
    assert res["state"] == "published" and res["video_id"] == vid
    assert res["url"] == f"https://www.facebook.com/reel/{vid}"
    assert r["bytes"] == reels["vertical"].read_bytes() and r["description"] == "Hello Page"
    assert r["video_state"] == "PUBLISHED" and f"FBUPLOAD {vid}" in meta.calls


def test_facebook_needs_page_permission(meta, reels):
    instagram.connect("EAAgood")
    meta.permissions.remove("pages_manage_posts")
    with pytest.raises(facebook.FBError, match="lacks pages_manage_posts"):
        facebook.publish_reel(str(reels["vertical"]), "x")
    assert not meta.fb_reels


def test_facebook_reel_length(meta, reels):
    instagram.connect("EAAgood")
    with pytest.raises(ValueError, match="3-90 s"):
        facebook.publish_reel(str(reels["short"]), "x")
