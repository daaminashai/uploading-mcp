# youtube-shorts-mcp

An MCP server (and a small CLI) that uploads finished videos to YouTube as Shorts through the
[YouTube Data API v3](https://developers.google.com/youtube/v3/docs/videos/insert). It works on a headless box:
you sign in once from your phone with a short code.

| tool | what it does |
|---|---|
| `connect_youtube` | link a channel: returns a URL + code to enter on any device, then (called again) finishes |
| `channel_info` | which channel is linked (name, handle, subscribers, video count) |
| `check_short` | inspect a local file: duration, orientation, codecs, and whether it will count as a Short |
| `upload_short` | upload a file as a Short (title, description, tags, privacy, schedule, kids/synthetic flags) |
| `video_status` | processing status, privacy, schedule, rejection/failure reason |
| `update_video` | change title/description/tags, publish a private video, schedule it, fix the flags |
| `list_uploads` | the channel's latest uploads with their status |

Uploads go up **private** unless you say otherwise, so nothing reaches the audience until you publish it
(`update_video` with `privacy: "public"`) or schedule it (`publish_at`).

## One-time setup

### 1. A Google Cloud project with the API on

1. Go to <https://console.cloud.google.com/>, create a project (e.g. "shorts-uploader").
2. **APIs & Services → Library**, search "YouTube Data API v3", **Enable**.

### 2. The OAuth consent screen

**Google Auth Platform → Branding / Audience** (older consoles call it "OAuth consent screen"):

- User type **External**, an app name, your email as support and developer contact.
- **Audience:** while the app is in **Testing**, add the Google account that owns the channel under *Test users*.
  Testing-mode sign-ins expire after **7 days** (then run `connect` again). To avoid that, press **Publish app**
  ("In production"). Google keeps that button greyed out until the Branding page is complete, which in practice
  means an application home page and privacy policy link on a domain you list under *Authorised domains*.
  You don't need Google's verification for your own use: you'll see a "Google hasn't verified this app" screen
  when signing in; click *Continue* (or *Advanced → Go to …*).

### 3. An OAuth client of type "TVs and Limited Input devices"

**APIs & Services → Credentials → Create credentials → OAuth client ID**, application type
**TVs and Limited Input devices** (this type allows sign-in by code, so it works on a server with no browser).
Download the JSON and put it here:

```bash
mkdir -p ~/.config/youtube-shorts-mcp && chmod 700 ~/.config/youtube-shorts-mcp
mv ~/Downloads/client_secret_*.json ~/.config/youtube-shorts-mcp/client_secret.json
chmod 600 ~/.config/youtube-shorts-mcp/client_secret.json
```

A "Desktop app" or "Web application" client won't work: Google refuses the code sign-in for those types.

### 4. Install

```bash
git clone https://github.com/daaminashai/uploading-mcp && cd uploading-mcp && uv venv && uv pip install -e .
```

(or `python3 -m venv .venv && .venv/bin/pip install -e .`). Needs Python 3.10+ and `ffprobe` (from ffmpeg).

### 5. Link the channel

```bash
.venv/bin/youtube-shorts-mcp connect
```

It prints something like `Open https://www.google.com/device and enter ABCD-EFGH`. Do that on your phone, sign in
with the account that owns the channel, and **pick the channel** (brand accounts show up in the picker). The
terminal then prints the linked channel. Or skip this step and ask Claude to "connect YouTube": the
`connect_youtube` tool gives you the same code.

### 6. Add it to Claude Code

```bash
claude mcp add --scope user youtube-shorts -- "$PWD/.venv/bin/youtube-shorts-mcp"   # run inside the repo folder
```

Any other MCP client: command `/path/to/.venv/bin/youtube-shorts-mcp`, no arguments (stdio).

## Using it

Ask for it in plain words, e.g. *"upload ~/videos/airdrop.mp4 as a Short titled 'How AirDrop actually
works', private"*, then *"make it public"* or *"schedule it for tomorrow 9am"*.

From a terminal:

```bash
youtube-shorts-mcp check ~/videos/airdrop.mp4
youtube-shorts-mcp upload ~/videos/airdrop.mp4 --title "How AirDrop actually works" \
    --description "..." --tags "airdrop,iphone,Hack Club" --publish-at 2026-12-16T09:00:00-05:00
youtube-shorts-mcp status VIDEO_ID
youtube-shorts-mcp list
youtube-shorts-mcp whoami
youtube-shorts-mcp connect --reconnect     # switch channel
youtube-shorts-mcp logout                  # revoke and delete the saved sign-in
```

## What makes it a Short

The API has no "Short" switch. YouTube puts an upload in Shorts by itself when it is **vertical or square and at
most 3 minutes long**. `upload_short` checks the file with ffprobe first (it reads phone rotation tags too) and
refuses landscape or longer videos unless you pass `allow_non_short` (they'd become regular videos). It also adds
`#Shorts` to the end of the description when neither the title nor the description has it (`add_shorts_hashtag:
false` to skip).

## Limits and rules worth knowing

- **Quota** (per the API docs, Dec 2026): uploads use their own bucket, 1 unit each, by default **100 uploads a day**
  per Google Cloud project. A channel can also hit YouTube's own daily upload limit (`uploadLimitExceeded`).
- **Title** at most 100 characters, **description** at most 5,000, **tags** at most 500 characters in total by
  YouTube's count. YouTube rejects `<` and `>` in titles and descriptions; the tool says so before uploading.
- **`publish_at`** needs a time zone offset (`-05:00` for US Eastern) and keeps the video private until then.
  Making a scheduled video public or unlisted cancels the schedule.
- **`contains_synthetic_media`** is YouTube's altered/synthetic content disclosure: set it when realistic-looking
  generated or altered footage (AI or photoreal 3D) could be taken for a real person, place or event.
- **`made_for_kids`** is the COPPA declaration; it defaults to false.
- **Category** defaults to 28 (Science & Technology). 27 is Education, 24 Entertainment, 22 People & Blogs.

## Where things are kept

`~/.config/youtube-shorts-mcp/` (or `$YT_SHORTS_HOME`): `client_secret.json` (yours), `token.json` (the saved
sign-in, mode 0600), `pending_device.json` (a code waiting for approval). `$YT_SHORTS_CLIENT_SECRET` can point at
the client JSON elsewhere. None of these belong in git.

## How it works

`auth.py` does the OAuth device flow and token refresh. `youtube.py` talks to the REST API with httpx: a resumable
upload in 8 MiB chunks that asks the server where it got to and resumes after network errors or 5xx answers
(with backoff), refreshes the access token on 401, and sends whole parts back on `videos.update` so unchanged
fields (tags, `embeddable`…) survive. `core.py` holds the checks and the operations shared by `server.py` (MCP)
and `__main__.py` (CLI).

## Tests

```bash
uv pip install -e '.[test]' && .venv/bin/python -m pytest -q tests
```

They run against a local mock of Google's OAuth and YouTube endpoints (`tests/mock_google.py`), including
dropped chunks, expired tokens, a revoked sign-in and a full MCP session over stdio. They never touch a real
channel.
