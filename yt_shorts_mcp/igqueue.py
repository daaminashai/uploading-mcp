"""Publishing Reels now or later.

Instagram's API has no publish time, so a schedule lives here: `ig_queue.json` in the config dir lists prepared
Reels (already uploaded and processed by Instagram) with the time to publish them, and a small detached worker
(`uploading-mcp ig-worker`) sleeps until each one is due and publishes it. Only one worker runs at a time (a lock
file), it exits when nothing is left, and the MCP server restarts it on start-up if jobs are waiting (for example
after a reboot). Meta discards a prepared Reel 24 hours after it was uploaded, so a schedule can be at most 23
hours ahead.
"""
from __future__ import annotations

import fcntl
import json
import os
import secrets
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from . import auth, core, instagram

MAX_AHEAD = 23 * 3600


def _paths():
    h = auth.home()
    return h / "ig_queue.json", h / "ig_queue.lock", h / "ig_worker.lock", h / "ig_worker.log"


@contextmanager
def _queue():
    """Read-modify-write the queue under a lock. Yields the job list; changes are saved on exit."""
    qpath, lpath, _, _ = _paths()
    with open(lpath, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            jobs = json.loads(qpath.read_text()) if qpath.exists() else []
            yield jobs
            auth._write_private(qpath, jobs)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _public(job: dict) -> dict:
    return {k: v for k, v in job.items() if k not in ("container_id", "publish_ts")}


def list_jobs(include_done: bool = False) -> list[dict]:
    with _queue() as jobs:
        return [_public(j) for j in jobs if include_done or j["status"] == "scheduled"]


def cancel(job_id: str) -> dict:
    with _queue() as jobs:
        for j in jobs:
            if j["id"] == job_id:
                if j["status"] != "scheduled":
                    raise ValueError(f"Job {job_id} is already {j['status']}.")
                j["status"] = "cancelled"
                return _public(j)
    raise ValueError(f"No scheduled Reel with id {job_id}.")


def publish_reel(path: str, caption: str = "", publish_at: str | None = None, *, video_url: str | None = None,
                 method: str = "auto", **params) -> dict:
    """Upload and process a Reel, then publish it now or queue it for `publish_at` (ISO 8601 with offset)."""
    due = None
    if publish_at:
        due = datetime.fromisoformat(core.parse_publish_at(publish_at).replace("Z", "+00:00")).timestamp()
        if due - time.time() > MAX_AHEAD:
            raise ValueError("Instagram keeps a prepared Reel for 24 hours, so publish_at can be at most 23 hours "
                             "from now. Schedule it later, closer to the time.")
    prep = instagram.prepare_reel(path, caption, video_url=video_url, method=method, **params)
    if due is None:
        return {"status": "published", **instagram.publish_container(prep["container_id"]),
                "method": prep["method"], "settings": prep["settings"], "warnings": prep["warnings"]}
    job = {"id": secrets.token_hex(4), "status": "scheduled", "publish_at": _iso(due), "publish_ts": due,
           "container_id": prep["container_id"], "file": prep["file"], "caption": caption[:80],
           "account": (instagram.load_token() or {}).get("username"), "created_at": _iso(time.time())}
    with _queue() as jobs:
        jobs.append(job)
    worker = ensure_worker()
    return {**_public(job), "method": prep["method"], "settings": prep["settings"], "warnings": prep["warnings"],
            "worker": worker}


def run_due(now: float | None = None) -> list[dict]:
    """Publish every scheduled job that is due. Returns what happened to each."""
    now = time.time() if now is None else now
    with _queue() as jobs:
        due = [dict(j) for j in jobs if j["status"] == "scheduled" and j["publish_ts"] <= now]
    done = []
    for j in due:
        with _queue() as jobs:                       # skip it if it was cancelled meanwhile
            live = next((x for x in jobs if x["id"] == j["id"]), None)
            if not live or live["status"] != "scheduled":
                continue
            live["status"] = "publishing"
        try:
            res = instagram.publish_container(j["container_id"])
            status, extra = "published", {"result": res}
        except Exception as e:  # noqa: BLE001 - recorded on the job for the user to see
            status, extra = "failed", {"error": str(e)}
        with _queue() as jobs:
            for x in jobs:
                if x["id"] == j["id"]:
                    x.update(status=status, finished_at=_iso(time.time()), **extra)
                    done.append(_public(x))
    return done


def next_due() -> float | None:
    with _queue() as jobs:
        ts = [j["publish_ts"] for j in jobs if j["status"] == "scheduled"]
    return min(ts) if ts else None


def run_worker(sleep=time.sleep, clock=time.time) -> int:
    """The detached worker's loop. Exits 0 when no job is left, or at once if another worker holds the lock."""
    _, _, wlock_path, _ = _paths()
    with open(wlock_path, "a") as wl:
        try:
            fcntl.flock(wl, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        with _queue() as jobs:                       # a crash mid-publish leaves "publishing": report it
            for j in jobs:
                if j["status"] == "publishing":
                    j.update(status="failed", error="the worker stopped while publishing; check Instagram "
                                                    "before retrying")
        while True:
            for r in run_due(clock()):
                print(f"{_iso(clock())} {r['id']} {r['status']} {r.get('result') or r.get('error')}", flush=True)
            nxt = next_due()
            if nxt is None:
                return 0
            sleep(max(1.0, min(60.0, nxt - clock())))


def worker_running() -> bool:
    _, _, wlock_path, _ = _paths()
    with open(wlock_path, "a") as wl:
        try:
            fcntl.flock(wl, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(wl, fcntl.LOCK_UN)
        return False


def ensure_worker() -> str:
    """Start the detached worker if jobs are waiting and none is running."""
    if next_due() is None:
        return "idle"
    if worker_running():
        return "running"
    _, _, _, log = _paths()
    with open(log, "a") as out:
        subprocess.Popen([sys.executable, "-m", "yt_shorts_mcp", "ig-worker"], stdin=subprocess.DEVNULL,
                         stdout=out, stderr=out, start_new_session=True, close_fds=True, env=os.environ.copy())
    return "started"
