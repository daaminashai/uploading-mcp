import asyncio
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
from mock_google import Mock

from yt_shorts_mcp import auth, core
from yt_shorts_mcp.youtube import ApiError, YouTube

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg/ffprobe")


def make_video(path: Path, w: int, h: int, seconds: float, rotate: int | None = None) -> Path:
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s={w}x{h}:r=30:d={seconds}",
           "-f", "lavfi", "-i", f"sine=d={seconds}", "-c:v", "libx264", "-b:v", "6M", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-shortest"]
    subprocess.run(cmd + [str(path)], check=True)
    if rotate is not None:      # tag a rotation the way phones do, without re-encoding
        out = path.with_name(path.stem + "_rot.mp4")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-display_rotation", str(rotate), "-i", str(path),
                        "-c", "copy", str(out)], check=True)
        return out
    return path


@pytest.fixture(scope="session")
def videos(tmp_path_factory):
    d = tmp_path_factory.mktemp("vids")
    return {"vertical": make_video(d / "v.mp4", 1080, 1920, 2),
            "landscape": make_video(d / "h.mp4", 1920, 1080, 2),
            "rotated": make_video(d / "r.mp4", 1920, 1080, 1, rotate=90)}


@pytest.fixture
def google(tmp_path, monkeypatch):
    m = Mock()
    monkeypatch.setenv("YT_SHORTS_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("YT_SHORTS_OAUTH_BASE", m.base)
    monkeypatch.setenv("YT_SHORTS_API_BASE", m.base)
    auth.home().joinpath("client_secret.json").write_text(json.dumps(
        {"installed": {"client_id": "tv-client", "client_secret": "s3cret"}}))
    core._client = None
    yield m
    core._client = None
    m.close()


def connect(google):
    first = core.connect()
    assert first["status"] == "waiting_for_user" and first["user_code"] == "ABCD-EFGH"
    second = core.connect(wait_seconds=10)
    assert second["status"] == "connected", second
    return second


# ---- metadata ----------------------------------------------------------------------------------------------

def test_metadata_defaults_and_hashtag():
    body, notes = core.build_metadata("How AirDrop works", "A short explainer.", ["airdrop", "how it works"])
    assert body["status"] == {"privacyStatus": "private", "selfDeclaredMadeForKids": False,
                              "containsSyntheticMedia": False}
    assert body["snippet"]["description"].endswith("#Shorts")
    assert body["snippet"]["categoryId"] == "28"
    assert notes
    body, notes = core.build_metadata("Wow #shorts", "x")
    assert "#Shorts" not in body["snippet"]["description"] and not notes


@pytest.mark.parametrize("kw, msg", [
    ({"title": ""}, "required"),
    ({"title": "x" * 101}, "100"),
    ({"title": "a < b"}, "'<'"),
    ({"title": "ok", "description": "a -> b"}, "'>'"),
    ({"title": "ok", "privacy": "secret"}, "privacy"),
    ({"title": "ok", "tags": ["x" * 300, "y" * 300]}, "500"),
    ({"title": "ok", "publish_at": "2020-01-01T00:00:00Z"}, "past"),
    ({"title": "ok", "publish_at": "2099-01-01T00:00:00"}, "timezone"),
    ({"title": "ok", "publish_at": "tomorrow"}, "ISO"),
    ({"title": "ok", "privacy": "public", "publish_at": "2099-01-01T00:00:00Z"}, "private"),
])
def test_metadata_rejects(kw, msg):
    with pytest.raises(ValueError, match=msg):
        core.build_metadata(**kw)


def test_publish_at_converts_to_utc():
    t = (datetime.now(timezone(timedelta(hours=-5))) + timedelta(days=1)).replace(microsecond=0)
    body, _ = core.build_metadata("ok", publish_at=t.isoformat())
    assert body["status"]["publishAt"] == t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_tags_length_counts_quotes_and_separators():
    assert core.tags_length(["ab", "c d"]) == 2 + 5 + 1


# ---- file checks -------------------------------------------------------------------------------------------

def test_check_short(videos):
    ok = core.check_short(str(videos["vertical"]))
    assert ok["is_short"] and ok["file"]["width"] == 1080 and ok["file"]["height"] == 1920
    assert ok["file"]["mime_type"] == "video/mp4" and ok["file"]["audio_codec"] == "aac"
    bad = core.check_short(str(videos["landscape"]))
    assert not bad["is_short"] and "landscape" in bad["problems"][0]
    rot = core.check_short(str(videos["rotated"]))       # stored 1920x1080, displayed 1080x1920
    assert rot["is_short"], rot
    with pytest.raises(FileNotFoundError):
        core.check_short("/nonexistent.mp4")
    junk = videos["vertical"].with_name("notes.txt")
    junk.write_text("not a video")
    res = core.check_short(str(junk))
    assert not res["is_short"] and "can't read" in res["problems"][0]


# ---- sign-in -----------------------------------------------------------------------------------------------

def test_not_connected_message(google, videos):
    with pytest.raises(auth.NotConnected, match="connect"):
        core.upload_short(str(videos["vertical"]), "t")


def test_device_flow_connects_and_saves_private_token(google):
    res = connect(google)
    assert res["channel"]["title"] == "Mock Channel" and res["channel"]["handle"] == "@mock"
    tok = auth.home() / "token.json"
    assert oct(tok.stat().st_mode & 0o777) == "0o600"
    assert json.loads(tok.read_text())["refresh_token"] == "rt-1"
    assert core.connect()["status"] == "connected"                # already linked
    assert core.connect(reconnect=True)["status"] == "waiting_for_user"


def test_wrong_client_type_explained(google):
    auth.home().joinpath("client_secret.json").write_text(json.dumps(
        {"installed": {"client_id": "desktop-client", "client_secret": "x"}}))
    with pytest.raises(auth.AuthError, match="TVs and Limited Input"):
        core.connect()


def test_missing_client_secret_explained(google):
    auth.home().joinpath("client_secret.json").unlink()
    with pytest.raises(auth.AuthError, match="Create credentials"):
        core.connect()


def test_revoked_refresh_token(google):
    connect(google)
    t = json.loads((auth.home() / "token.json").read_text())
    t["expires_at"] = 0
    (auth.home() / "token.json").write_text(json.dumps(t))
    google.revoked.append("rt-1")
    with pytest.raises(auth.NotConnected, match="connect step again"):
        core.channel_info()


# ---- upload, status, update, list --------------------------------------------------------------------------

def test_upload_short_end_to_end(google, videos):
    connect(google)
    res = core.upload_short(str(videos["vertical"]), "How AirDrop works", "Explainer", ["airdrop"],
                            notify_subscribers=False, language="en")
    vid = res["video_id"]
    assert res["url"] == f"https://youtube.com/shorts/{vid}"
    assert res["privacy"] == "private"
    stored = google.videos[vid]
    assert stored["_bytes"] == videos["vertical"].read_bytes()
    assert stored["snippet"]["defaultAudioLanguage"] == "en"
    assert google.insert_params["notifySubscribers"] == "false"
    assert google.insert_params["part"] == "snippet,status"
    st = core.video_status(vid)
    assert st["processing"] == "succeeded" and st["upload_status"] == "uploaded"


def test_landscape_refused_unless_allowed(google, videos):
    connect(google)
    with pytest.raises(ValueError, match="wouldn't be a Short"):
        core.upload_short(str(videos["landscape"]), "Wide")
    res = core.upload_short(str(videos["landscape"]), "Wide", allow_non_short=True)
    assert any("landscape" in n for n in res["notes"])


def test_chunked_upload_resumes_after_errors(google, videos):
    connect(google)
    google.fail_chunks = {2, 3, 5}           # partial writes + 503s, two in a row
    sleeps = []
    y = YouTube(sleep=sleeps.append)
    seen = []
    v = y.upload(videos["vertical"], {"snippet": {"title": "chunks", "categoryId": "28"},
                                     "status": {"privacyStatus": "private"}},
                 chunk_size=256 * 1024, on_progress=lambda d, t: seen.append(d))
    data = videos["vertical"].read_bytes()
    assert len(data) > 4 * 256 * 1024, "test video too small to exercise chunking"
    assert google.videos[v["id"]]["_bytes"] == data
    assert len(sleeps) == 3 and seen[-1] == len(data)


def test_upload_gives_up_eventually(google, videos):
    connect(google)
    google.fail_chunks = set(range(1, 100))
    y = YouTube(sleep=lambda s: None, max_retries=3)
    with pytest.raises(ApiError, match="gave up after 3 retries"):
        y.upload(videos["vertical"], {"snippet": {"title": "x", "categoryId": "28"}}, chunk_size=256 * 1024)


def test_access_token_refreshed_on_401(google, videos):
    connect(google)
    google.expire_after = 1                  # each access token works for one call, then 401s
    core.channel_info()
    core.channel_info()
    assert google.refreshes >= 1


def test_api_error_has_hint(google, videos):
    connect(google)
    with pytest.raises(ValueError, match="No video"):
        core.video_status("nope")
    with pytest.raises(ApiError, match="videoNotFound"):
        core.update_video("nope", privacy="public")


def test_update_keeps_other_fields(google, videos):
    connect(google)
    vid = core.upload_short(str(videos["vertical"]), "T", "D", ["a", "b"])["video_id"]
    google.videos[vid]["status"]["embeddable"] = True
    res = core.update_video(vid, privacy="public")
    body = google.last_update_body
    assert body["status"]["privacyStatus"] == "public" and body["status"]["embeddable"] is True
    assert "snippet" not in body and res["privacy"] == "public"
    core.update_video(vid, title="New title")
    assert google.last_update_body["snippet"] == {"title": "New title", "description": "D\n\n#Shorts",
                                                  "tags": ["a", "b"], "categoryId": "28"}
    later = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
    vid2 = core.upload_short(str(videos["vertical"]), "Sched")["video_id"]
    core.update_video(vid2, publish_at=later)
    assert google.last_update_body["status"]["privacyStatus"] == "private"
    assert google.last_update_body["status"]["publishAt"].endswith("Z")
    core.update_video(vid2, privacy="public")                # publishing now drops the schedule
    assert "publishAt" not in google.last_update_body["status"]
    with pytest.raises(ValueError, match="Nothing to change"):
        core.update_video(vid2)


def test_list_uploads(google, videos):
    connect(google)
    a = core.upload_short(str(videos["vertical"]), "first")["video_id"]
    b = core.upload_short(str(videos["vertical"]), "second")["video_id"]
    vids = core.list_uploads(5)["videos"]
    assert [v["video_id"] for v in vids] == [b, a]


def test_logout_revokes(google):
    connect(google)
    assert auth.disconnect() and "rt-1" in google.revoked
    assert not auth.is_connected()


# ---- the MCP server over stdio -----------------------------------------------------------------------------

def is_error(res):                       # SDK 2.x snake_case, 1.x camelCase
    return getattr(res, "is_error", None) or getattr(res, "isError", False)


def structured(res):
    return getattr(res, "structured_content", None) or getattr(res, "structuredContent", None)


def test_mcp_stdio(google, videos, tmp_path):
    connect(google)
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    env = {**os.environ}
    params = StdioServerParameters(command=sys.executable, args=["-m", "yt_shorts_mcp"], env=env)

    async def run():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            names = {t.name for t in (await s.list_tools()).tools}
            assert names == {"connect_youtube", "channel_info", "check_short", "upload_short", "video_status",
                             "update_video", "list_uploads"}
            res = await s.call_tool("upload_short", {"path": str(videos["vertical"]), "title": "Over MCP",
                                                     "tags": ["mcp"]})
            assert not is_error(res), res
            out = structured(res) or json.loads(res.content[0].text)
            assert out["url"].startswith("https://youtube.com/shorts/")
            bad = await s.call_tool("upload_short", {"path": str(videos["landscape"]), "title": "x"})
            assert is_error(bad) and "wouldn't be a Short" in bad.content[0].text
            info = await s.call_tool("channel_info", {})
            assert "Mock Channel" in info.content[0].text

    asyncio.run(run())
