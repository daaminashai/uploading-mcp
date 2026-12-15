"""Google OAuth for a headless box: the device flow ("TVs and Limited Input devices" client).

You run `connect`, open the printed URL on any phone or laptop, type the code, pick the channel. The refresh token
is saved under the config dir (0600) and access tokens are refreshed from it as needed.

Files in the config dir (default ~/.config/youtube-shorts-mcp, or $YT_SHORTS_HOME):
  client_secret.json   the OAuth client you download from Google Cloud (you put it there)
  token.json           refresh/access token for the linked channel (written here)
  pending_device.json  a device code waiting for approval (written here, deleted once used)
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import httpx

# The device flow does not allow the narrower youtube.upload scope; `youtube` covers upload, status, edits, listing.
SCOPE = "https://www.googleapis.com/auth/youtube"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


class AuthError(Exception):
    pass


class NotConnected(AuthError):
    pass


def home() -> Path:
    p = Path(os.environ.get("YT_SHORTS_HOME") or Path.home() / ".config" / "youtube-shorts-mcp").expanduser()
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    return p


def oauth_base() -> str:
    return os.environ.get("YT_SHORTS_OAUTH_BASE", "https://oauth2.googleapis.com").rstrip("/")


def _write_private(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def _read(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None


def client_secret_path() -> Path:
    env = os.environ.get("YT_SHORTS_CLIENT_SECRET")
    return Path(env).expanduser() if env else home() / "client_secret.json"


def load_client() -> tuple[str, str]:
    """(client_id, client_secret) from the JSON Google gives you ({"installed": {...}} or a flat object)."""
    path = client_secret_path()
    data = _read(path)
    if data is None:
        raise AuthError(
            f"No OAuth client at {path}. Create one in Google Cloud Console (APIs & Services > Credentials > "
            "Create credentials > OAuth client ID > type 'TVs and Limited Input devices'), download the JSON "
            f"and save it there. See the README for the full steps.")
    for key in ("installed", "web"):
        if key in data:
            data = data[key]
            break
    try:
        return data["client_id"], data["client_secret"]
    except KeyError:
        raise AuthError(f"{path} has no client_id/client_secret; is it the OAuth client JSON from Google Cloud?")


def _oauth_error(r: httpx.Response) -> tuple[str, str]:
    try:
        j = r.json()
    except ValueError:
        return f"http_{r.status_code}", r.text[:300]
    return str(j.get("error") or f"http_{r.status_code}"), str(j.get("error_description") or "")


# ---- device flow -----------------------------------------------------------------------------------------------

def start_device_flow(http: httpx.Client | None = None) -> dict:
    """Ask Google for a user code. Returns {user_code, verification_url, expires_at, interval}."""
    client_id, _ = load_client()
    http = http or httpx.Client(timeout=30)
    r = http.post(f"{oauth_base()}/device/code", data={"client_id": client_id, "scope": SCOPE})
    if r.status_code != 200:
        err, desc = _oauth_error(r)
        hint = ""
        if err in ("invalid_client", "unauthorized_client") or "client type" in desc.lower():
            hint = (" The OAuth client must be of type 'TVs and Limited Input devices' (a 'Desktop app' or "
                    "'Web application' client can't use this sign-in flow).")
        raise AuthError(f"Google refused the device code request: {err} {desc}.{hint}".strip())
    j = r.json()
    pending = {
        "device_code": j["device_code"],
        "user_code": j["user_code"],
        "verification_url": j.get("verification_url") or j.get("verification_uri"),
        "expires_at": time.time() + int(j.get("expires_in", 1800)),
        "interval": int(j.get("interval", 5)),
    }
    _write_private(home() / "pending_device.json", pending)
    return {k: v for k, v in pending.items() if k != "device_code"}


def pending_device_flow() -> dict | None:
    p = _read(home() / "pending_device.json")
    if p and p["expires_at"] > time.time():
        return p
    return None


def poll_device_flow(wait: float = 0, http: httpx.Client | None = None) -> str:
    """Poll the pending device code for up to `wait` seconds.

    Returns "authorized", "pending", "denied", "expired" or "none" (nothing pending)."""
    pending = pending_device_flow()
    if not pending:
        return "none"
    client_id, client_secret = load_client()
    http = http or httpx.Client(timeout=30)
    interval = max(1, pending["interval"])
    deadline = time.time() + wait
    while True:
        r = http.post(f"{oauth_base()}/token", data={
            "client_id": client_id, "client_secret": client_secret,
            "device_code": pending["device_code"], "grant_type": DEVICE_GRANT})
        if r.status_code == 200:
            _save_token(r.json(), client_id, fresh=True)   # may be a different channel: don't reuse the old token
            (home() / "pending_device.json").unlink(missing_ok=True)
            return "authorized"
        err, desc = _oauth_error(r)
        if err == "slow_down":
            interval += 5
        elif err == "authorization_pending":
            pass
        elif err == "access_denied":
            (home() / "pending_device.json").unlink(missing_ok=True)
            return "denied"
        elif err in ("expired_token", "invalid_grant"):
            (home() / "pending_device.json").unlink(missing_ok=True)
            return "expired"
        else:
            raise AuthError(f"Google refused the sign-in: {err} {desc}".strip())
        if time.time() + interval > deadline or time.time() + interval > pending["expires_at"]:
            return "pending"
        time.sleep(interval)


# ---- tokens ----------------------------------------------------------------------------------------------------

def _save_token(j: dict, client_id: str, fresh: bool = False) -> None:
    old = {} if fresh else (_read(home() / "token.json") or {})
    tok = {
        "client_id": client_id,
        "refresh_token": j.get("refresh_token") or old.get("refresh_token"),
        "access_token": j["access_token"],
        "expires_at": time.time() + int(j.get("expires_in", 3600)),
        "scope": j.get("scope", old.get("scope", SCOPE)),
    }
    if not tok["refresh_token"]:
        raise AuthError("Google returned no refresh token; run the connect step again.")
    _write_private(home() / "token.json", tok)


def is_connected() -> bool:
    return (home() / "token.json").exists()


def access_token(force_refresh: bool = False, http: httpx.Client | None = None) -> str:
    tok = _read(home() / "token.json")
    if not tok:
        raise NotConnected("No YouTube channel is connected yet. Run the connect step first "
                           "(the `connect_youtube` tool, or `youtube-shorts-mcp connect` in a terminal).")
    if not force_refresh and tok.get("access_token") and tok.get("expires_at", 0) > time.time() + 60:
        return tok["access_token"]
    client_id, client_secret = load_client()
    http = http or httpx.Client(timeout=30)
    r = http.post(f"{oauth_base()}/token", data={
        "client_id": client_id, "client_secret": client_secret,
        "refresh_token": tok["refresh_token"], "grant_type": "refresh_token"})
    if r.status_code != 200:
        err, desc = _oauth_error(r)
        if err == "invalid_grant":
            raise NotConnected(f"The saved YouTube sign-in no longer works ({desc or err}): it was revoked, expired "
                               "(apps in 'Testing' publishing status get 7-day refresh tokens) or the password "
                               "changed. Run the connect step again.")
        raise AuthError(f"Token refresh failed: {err} {desc}".strip())
    _save_token(r.json(), client_id)
    return r.json()["access_token"]


def disconnect(http: httpx.Client | None = None) -> bool:
    """Revoke the saved token at Google and delete it. Returns whether there was one."""
    tok = _read(home() / "token.json")
    (home() / "pending_device.json").unlink(missing_ok=True)
    if not tok:
        return False
    http = http or httpx.Client(timeout=30)
    try:
        http.post(f"{oauth_base()}/revoke", data={"token": tok["refresh_token"]})
    except httpx.HTTPError:
        pass
    (home() / "token.json").unlink(missing_ok=True)
    return True
