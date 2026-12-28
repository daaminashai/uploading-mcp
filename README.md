# uploading-mcp

An MCP server (and a small CLI) that publishes finished vertical videos as **YouTube Shorts** (through the
[YouTube Data API v3](https://developers.google.com/youtube/v3/docs/videos/insert)) and **Instagram Reels**
(through Meta's [Instagram Graph API](https://developers.facebook.com/docs/instagram-platform/content-publishing/)).
It works on a headless box.

| tool | what it does |
|---|---|
| `connect_youtube` | link a YouTube channel: returns a URL + code to enter on any device, then (called again) finishes |
| `channel_info` | which channel is linked (name, handle, subscribers, video count) |
| `check_short` | inspect a local file: duration, orientation, codecs, and whether it will count as a Short |
| `upload_short` | upload a file as a Short (title, description, tags, privacy, schedule, kids/synthetic flags) |
| `video_status` | processing status, privacy, schedule, rejection/failure reason |
| `update_video` | change title/description/tags, publish a private video, schedule it, fix the flags |
| `list_uploads` | the channel's latest uploads with their status |
| `instagram_account` | which Instagram account is connected, followers, token expiry, API posts used today |
| `check_reel` | check a local file against Instagram's Reel limits |
| `publish_reel` | publish a file as a **trial** Reel (default) or a normal one, now or at `publish_at` (caption, cover frame, collaborators, AI label) |
| `scheduled_reels` / `cancel_scheduled_reel` | Reels waiting for their publish time; cancel one |
| `list_instagram_posts` | the account's latest posts with links, likes and comments |

YouTube uploads go up **private** unless you say otherwise. **Instagram has no private or draft state**: a Reel is
public the moment it's published, so the tools tell the agent to confirm account, file and caption first.

## Install

```bash
git clone https://github.com/daaminashai/uploading-mcp && cd uploading-mcp && uv venv && uv pip install -e .
```

(or `python3 -m venv .venv && .venv/bin/pip install -e .`). Needs Python 3.10+ and `ffprobe` (from ffmpeg).
The command is `.venv/bin/uploading-mcp` (`youtube-shorts-mcp` is the same program under its old name).

Add it to Claude Code (inside the repo folder):

```bash
claude mcp add --scope user uploading -- "$PWD/.venv/bin/uploading-mcp"
```

Any other MCP client: command `/path/to/.venv/bin/uploading-mcp`, no arguments (stdio).

Then set up whichever of the two you use.

## YouTube setup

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

### 4. Link the channel

```bash
.venv/bin/uploading-mcp connect
```

It prints something like `Open https://www.google.com/device and enter ABCD-EFGH`. Do that on your phone, sign in
with the account that owns the channel, and **pick the channel** (brand accounts show up in the picker). Or ask
Claude to "connect YouTube": the `connect_youtube` tool gives you the same code.

## Instagram setup

The account has to be an Instagram **professional account** (Business or Creator). You need a Meta app and an
access token for the account; the token kind decides how the video reaches Meta:

| token | get it from | how the video gets to Meta |
|---|---|---|
| **Instagram Login** (starts `IG…`) | the Meta App Dashboard, no Facebook Page needed | Meta downloads it from this machine: a throwaway HTTP server on port **8742** serves the file on an unguessable path for the few minutes it takes, then stops |
| **Facebook Login** (starts `EAA…`) | a Facebook Login app; the Instagram account must be linked to a Facebook Page | uploaded directly (resumable upload); no open port needed |
| **Unified login** (Meta's recommended setup since 2026; graph.facebook.com) | the app's *API setup with Unified login*, which needs a business portfolio; no Facebook Page | uploaded directly; connect with `ig-connect --ig-user-id <the account's Instagram ID>` |

Meta only allows direct uploads of local files with Facebook Login tokens, hence the serving trick for the
simpler Instagram Login route. **Trial reels are always served by URL**, whatever the token: Meta's direct
upload rejects trial-reel containers (`ProcessingFailedError`, seen 2026-12-17), so port 8742 has to be reachable
for them.

### 1. A Meta app with Instagram Login

1. <https://developers.facebook.com/apps> → **Create app**. Pick the Instagram use case ("Manage messaging &
   content on Instagram"; app type Business). The dashboard's wording changes from time to time.
2. In the app, open **Instagram → API setup with Instagram business login**.
3. **App roles → Roles → Add people → Instagram Tester**, enter the account's username. Accept the invite on
   Instagram: <https://www.instagram.com/accounts/manage_access/> → *Tester invites* (logged in as that account).
   The app can stay in Development mode for accounts that have a role on it; no App Review is needed.
4. Back in **API setup with Instagram business login → Generate access tokens**: **Add account**, log in as the
   account, allow the permissions (`instagram_business_basic`, `instagram_business_content_publish`), and copy the
   token. It lasts 60 days; the tool refreshes it every week while it's in use, so it doesn't run out.

### 1b. Or a Facebook Login token (what @projects.hackclub uses)

Newer apps may not offer Instagram business login at all, and the Unified login route needs whoever is signed in to
pass Meta's business-portfolio checks. The Facebook Login route only needs a Facebook account that manages the Page
linked to the Instagram account:

1. In the app: **Use cases → Instagram API → API setup with Facebook login** (the permissions are listed there).
2. <https://developers.facebook.com/tools/explorer/> → **Meta App**: your app → add `instagram_basic`,
   `instagram_content_publish`, `pages_show_list`, `pages_read_engagement`, `business_management` →
   **Generate Access Token**, and pick the Page and the Instagram account when asked.
3. Click the ⓘ next to the token → **Open in Access Token Tool** → **Extend Access Token** (Facebook asks for that
   account's password) and copy the long-lived token it shows. The short one from step 2 dies within hours.

Meta puts two dates on that token, and `ig-whoami` shows both and warns two weeks before either:

- **Token expiry:** about 60 days, or `never` (what @projects.hackclub's token has).
- **Data access:** 90 days after the last Facebook sign-in, even for a token that never expires. Only signing in
  again renews it.

Neither can be renewed from this machine; repeat steps 2–3 and `ig-connect` again then. The way around both is a
system user token from the business portfolio that owns the Page (the Unified login row above).

### 2. Save the token

```bash
.venv/bin/uploading-mcp ig-connect            # paste the token at the hidden prompt
# or:  uploading-mcp ig-connect --token-file token.txt     # or pipe it on stdin
.venv/bin/uploading-mcp ig-whoami             # account, followers, token expiry, posts used today
```

It's saved in `~/.config/youtube-shorts-mcp/ig_token.json` (mode 0600). For a Facebook Login token that can post
to several Instagram accounts, add `--username the_account`.

### 3. Let Meta reach the file (Instagram Login tokens only)

Meta fetches `http://<this machine's IP>:8742/<random>/<file>`. If a cloud firewall sits in front of the machine,
allow inbound TCP 8742 (or choose another port with `YT_SHORTS_IG_SERVE_PORT`). Behind NAT or a proxy, set
`YT_SHORTS_IG_PUBLIC_HOST` to the address Meta should use. If that's impossible, pass `video_url` (a public link
you host yourself) or use a Facebook Login token.

## Facebook Page Reels

The same Facebook Login token can post Reels to the Facebook Page linked to the Instagram account
(`facebook_page`, `publish_facebook_reel`, `facebook_reel_status`; CLI `fb-whoami`, `fb-publish`, `fb-status`).

1. In the app: **Use cases → Add use cases → Manage everything on your Page**. Without it Graph API Explorer
   doesn't offer `pages_manage_posts`.
2. Make the token as in 1b, adding `pages_manage_posts` to the permissions there, extend it, and run `ig-connect`
   again. `fb-whoami` lists any permission still missing.

The Page's own token is looked up from `/me/accounts` on each call and never saved. Page Reels are public as soon
as they finish processing (Facebook takes 3-90 s vertical videos).

## Using it

Ask for it in plain words: *"upload ~/videos/airdrop.mp4 as a Short titled 'How AirDrop actually works',
private"*, *"make it public"*, *"post it as a Reel with the caption in CAPTION.md at 6pm"*.

From a terminal:

```bash
# YouTube
uploading-mcp check ~/videos/airdrop.mp4
uploading-mcp upload ~/videos/airdrop.mp4 --title "How AirDrop actually works" \
    --description "..." --tags "airdrop,iphone,Hack Club" --publish-at 2026-12-16T09:00:00-05:00
uploading-mcp status VIDEO_ID
uploading-mcp list
uploading-mcp whoami
uploading-mcp connect --reconnect     # switch channel
uploading-mcp logout                  # revoke and delete the saved sign-in

# Instagram (publishing is public!)
uploading-mcp ig-check ~/videos/airdrop.mp4
uploading-mcp ig-publish ~/videos/airdrop.mp4 --caption-file CAPTION.txt          # now
uploading-mcp ig-publish ~/videos/airdrop.mp4 --caption "..." --publish-at 2026-12-16T18:00:00-05:00
uploading-mcp ig-scheduled            # waiting jobs (--all for finished ones too)
uploading-mcp ig-cancel JOB_ID
uploading-mcp ig-posts
uploading-mcp ig-logout
```

## How Instagram scheduling works

Instagram's API has no publish time. With `publish_at`, the Reel is uploaded and processed by Instagram right away
(so problems show up while you're there), and a small background worker (`uploading-mcp ig-worker`, started
automatically, one at a time, exits when nothing is left) makes the final publish call on time. The MCP server
restarts it at start-up if jobs are waiting, e.g. after a reboot. Meta discards a prepared Reel after 24 hours, so
`publish_at` can be at most **23 hours** ahead. Jobs live in `ig_queue.json`, the worker logs to `ig_worker.log`.

## Limits and rules worth knowing

**YouTube**

- **Quota** (per the API docs, Dec 2026): uploads use their own bucket, 1 unit each, by default **100 uploads a day**
  per Google Cloud project. A channel can also hit YouTube's own daily upload limit (`uploadLimitExceeded`).
- **What makes it a Short:** the API has no "Short" switch. YouTube puts an upload in Shorts by itself when it is
  **vertical or square and at most 3 minutes long**. `upload_short` checks the file with ffprobe first (it reads
  phone rotation tags too) and refuses landscape or longer videos unless you pass `allow_non_short`. It adds
  `#Shorts` to the description when neither title nor description has it (`add_shorts_hashtag: false` to skip).
- **Title** at most 100 characters, **description** at most 5,000, **tags** at most 500 characters in total by
  YouTube's count. YouTube rejects `<` and `>` in titles and descriptions; the tool says so before uploading.
- **`publish_at`** needs a time zone offset (`-05:00` for US Eastern) and keeps the video private until then.
  Making a scheduled video public or unlisted cancels the schedule.
- **`contains_synthetic_media`** is YouTube's altered/synthetic content disclosure: set it when realistic-looking
  generated or altered footage (AI or photoreal 3D) could be taken for a real person, place or event.
- **`made_for_kids`** is the COPPA declaration; it defaults to false.
- **Category** defaults to 28 (Science & Technology). 27 is Education, 24 Entertainment, 22 People & Blogs.

**Instagram** (Meta's docs, Dec 2026)

- **Posts:** 50 published through the API per account per 24 hours (one page of the docs says 100;
  `instagram_account` shows the real number).
- **Video:** MP4 or MOV, H.264 or HEVC, AAC audio at most 48 kHz, 23–60 fps, at most 1920 px wide, **3 s to 15 min**,
  at most **300 MB**; 9:16 recommended. `check_reel` checks all of this before anything is uploaded.
- **Caption:** at most 2,200 characters, 30 hashtags and 20 @mentions.
- **Trial reels are the default.** They're shown to non-followers first. `trial_graduation: "manual"` (default)
  keeps them trials until you share them to followers in the Instagram app; `"auto"` lets Instagram share them if
  they perform well; `trial: false` posts a normal Reel. CLI: `--not-trial`, `--auto-graduate`.
- **Quality:** files are sent byte for byte, never re-encoded. If an MP4's index (moov atom) sits at the end, it's
  remuxed losslessly to the front first (Meta asks for that); the frames stay identical. Instagram re-encodes
  everything on its side, so export the master at full quality (1080x1920, H.264 High, 30 fps, up to 25 Mbps,
  AAC 48 kHz).
- `share_to_feed` (default on) also puts the Reel in the profile grid; `thumb_offset_s` picks the cover frame;
  `collaborators` invites up to 3 accounts; `ai_generated` sets the "AI info" label.

## Where things are kept

`~/.config/youtube-shorts-mcp/` (or `$YT_SHORTS_HOME`): `client_secret.json` (yours), `token.json` (YouTube
sign-in, 0600), `pending_device.json` (a code waiting for approval), `ig_token.json` (Instagram token, 0600),
`ig_queue.json` and `ig_worker.log` (scheduled Reels). `$YT_SHORTS_CLIENT_SECRET` can point at the client JSON
elsewhere. None of these belong in git.

## How it works

- `auth.py` does Google's OAuth device flow and token refresh.
- `youtube.py` talks to the YouTube REST API with httpx: a resumable upload in 8 MiB chunks that asks the server
  where it got to and resumes after network errors or 5xx answers (with backoff), refreshes the access token on
  401, and sends whole parts back on `videos.update` so unchanged fields (tags, `embeddable`…) survive.
- `instagram.py` handles the Meta token (both kinds, weekly refresh), the Graph API calls (create a Reel
  container, upload or serve the file, poll until Instagram has processed it, publish), and the temporary file
  server. `igqueue.py` is the Instagram schedule and its worker.
- `media.py` probes files with ffprobe and checks them against both platforms' rules. `core.py` holds the YouTube
  operations; `server.py` (MCP) and `__main__.py` (CLI) sit on top.

## Tests

```bash
uv pip install -e '.[test]' && .venv/bin/python -m pytest -q tests
```

They run against local mocks of Google's and Meta's APIs (`tests/mock_google.py`, `tests/mock_meta.py`): dropped
chunks, expired and revoked tokens, both Instagram upload routes (including Meta downloading the served file),
processing errors, publishing limits, scheduling with the real background worker, and full MCP sessions over
stdio. They never touch a real account.
