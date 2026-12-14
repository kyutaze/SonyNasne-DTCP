#!/usr/bin/env python3
"""Shared file-queue and settings logic for the nasne rescue package.

Used by both the manager (resident) and the worker (one job per process).
Stdlib only, Python 3.8+ so the manager can also run on the DSM-bundled
interpreter when the bundled Python tree is absent (skeleton package).

Layout under the package var directory:

    var/
      config.json            settings (share name, port, nasne host, ...)
      auth.json              Web UI password hash (0600)
      credentials.env        DTCP-IP credentials (0600, written by manager
                             at registration time, never read back)
      credentials.meta.json  lengths only, recorded at registration time
      listing.json           last recording listing cache
      engine-data/           pydtcpip data dir (srm.bin etc.)
      logs/                  per-job logs
      queue/
        queued/<job-id>.json
        running/<job-id>.json
        done/<job-id>.json
        failed/<job-id>.json

State transitions are renames between the queue subdirectories, so a
power loss leaves every job in exactly one state directory.  Job JSON
updates are atomic (write temp file in the same directory, fsync,
rename).  A corrupt JSON file is reported as an error and is never
overwritten or deleted implicitly.
"""

import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import datetime
from pathlib import Path

# Identifiers (see synology/README.md).  Kept in one place
# for the Python side; build_spk.py mirrors them into INFO / ui/config.
PACKAGE_NAME = "nasne-rescue"
DISPLAY_NAME = "nasne 録画吸い出し機"
DEFAULT_PORT = 28580
# Emergency fallback only, used if config.json has no share_name
# (normally the install wizard always sets the chosen folder).
DEFAULT_SHARE_NAME = "nasne-rescue"
APP_ID = "com.markun.nasne-rescue"
VERSION = "0.1.2"

QUEUE_STATES = ("queued", "running", "done", "failed")

DEFAULT_SETTINGS = {
    "share_name": DEFAULT_SHARE_NAME,
    "port": DEFAULT_PORT,
    "nasne_host": "",
    "concurrency": 1,
    "fix_default": False,
    "timeout_sec": 0,
}


def now_iso():
    return datetime.now().isoformat(timespec="seconds")


def atomic_write_bytes(path, data, mode=None):
    """Write bytes atomically: temp file in same dir, fsync, rename."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(".%s.tmp-%d-%s" % (path.name, os.getpid(), secrets.token_hex(4)))
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            os.chmod(str(tmp), mode)
        os.replace(str(tmp), str(path))
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def atomic_write_json(path, obj, mode=None):
    data = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    atomic_write_bytes(path, data, mode=mode)


def read_json(path):
    """Read a JSON file.  Raises ValueError on corrupt content; the file
    is left untouched so a broken read never destroys existing data."""
    raw = Path(path).read_bytes()
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ValueError("corrupt JSON in %s: %s" % (path, exc))


class Layout(object):
    """Paths derived from the package var directory."""

    def __init__(self, var_dir):
        self.var = Path(var_dir)
        self.config_path = self.var / "config.json"
        self.auth_path = self.var / "auth.json"
        self.credentials_path = self.var / "credentials.env"
        self.credentials_meta_path = self.var / "credentials.meta.json"
        self.listing_path = self.var / "listing.json"
        # rescue.py list writes out/listings/*.json under its
        # --out-dir.  Listing must not depend on the rescue
        # destination share being writable, so it gets its own
        # directory under var/ instead of the share.
        self.listing_out_dir = self.var / "listings-out"
        self.engine_data_dir = self.var / "engine-data"
        self.logs_dir = self.var / "logs"
        self.queue_dir = self.var / "queue"

    def state_dir(self, state):
        return self.queue_dir / state

    def job_path(self, state, job_id):
        return self.state_dir(state) / (job_id + ".json")

    def ensure_dirs(self):
        for state in QUEUE_STATES:
            self.state_dir(state).mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.listing_out_dir.mkdir(parents=True, exist_ok=True)
        self.engine_data_dir.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------- settings

def load_settings(layout):
    settings = dict(DEFAULT_SETTINGS)
    if layout.config_path.exists():
        stored = read_json(layout.config_path)
        if isinstance(stored, dict):
            for key in DEFAULT_SETTINGS:
                if key in stored:
                    settings[key] = stored[key]
    return settings


def validate_settings(update):
    """Validate a partial settings update; returns cleaned dict."""
    cleaned = {}
    if "share_name" in update:
        value = str(update["share_name"]).strip()
        if not value or "/" in value or value in (".", ".."):
            raise ValueError("share_name が不正です")
        cleaned["share_name"] = value
    if "port" in update:
        port = int(update["port"])
        if not (1024 <= port <= 65535):
            raise ValueError("port は 1024-65535 の範囲で指定してください")
        cleaned["port"] = port
    if "nasne_host" in update:
        cleaned["nasne_host"] = str(update["nasne_host"]).strip()
    if "concurrency" in update:
        concurrency = int(update["concurrency"])
        if not (1 <= concurrency <= 4):
            raise ValueError("concurrency は 1-4 の範囲で指定してください")
        cleaned["concurrency"] = concurrency
    if "fix_default" in update:
        cleaned["fix_default"] = bool(update["fix_default"])
    if "timeout_sec" in update:
        timeout = int(update["timeout_sec"])
        if timeout < 0:
            raise ValueError("timeout_sec は 0 以上で指定してください")
        cleaned["timeout_sec"] = timeout
    return cleaned


def save_settings(layout, update):
    settings = load_settings(layout)
    settings.update(validate_settings(update))
    atomic_write_json(layout.config_path, settings)
    return settings


# --------------------------------------------------------------------- auth

_PBKDF2_ITERATIONS = 200000


def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, _PBKDF2_ITERATIONS
    )
    return {
        "algorithm": "pbkdf2-sha256",
        "iterations": _PBKDF2_ITERATIONS,
        "salt_hex": salt.hex(),
        "hash_hex": digest.hex(),
        "updated_at": now_iso(),
    }


def verify_password(record, password):
    try:
        salt = bytes.fromhex(record["salt_hex"])
        expected = bytes.fromhex(record["hash_hex"])
        iterations = int(record["iterations"])
    except Exception:
        return False
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations
    )
    return hmac.compare_digest(digest, expected)


def load_auth(layout):
    if not layout.auth_path.exists():
        return None
    record = read_json(layout.auth_path)
    return record if isinstance(record, dict) and "hash_hex" in record else None


def save_auth(layout, password):
    atomic_write_json(layout.auth_path, hash_password(password), mode=0o600)


# --------------------------------------------------------------------- jobs

def new_job_id():
    return "%s-%s" % (datetime.now().strftime("%Y%m%d%H%M%S"), secrets.token_hex(4))


def create_job(layout, recording, fix=False, force=False):
    """Create a queued job for one recording dict from the listing."""
    job_id = new_job_id()
    job = {
        "id": job_id,
        "status": "queued",
        "created_at": now_iso(),
        "started_at": None,
        "finished_at": None,
        "attempts": 0,
        "recording": {
            "id": recording.get("id"),
            "content_id": recording.get("content_id") or recording.get("id"),
            "title": recording.get("title") or "",
            "date": recording.get("date"),
            "channel_name": recording.get("channel_name"),
            "duration": recording.get("duration"),
            "size": recording_size(recording),
        },
        "options": {"fix": bool(fix), "force": bool(force)},
        "progress": {
            "bytes_done": 0,
            "bytes_total": recording_size(recording),
            "percent": None,
            "speed_bps": None,
            "updated_at": None,
        },
        "result": None,
        "error": None,
        "log_tail": [],
    }
    atomic_write_json(layout.job_path("queued", job_id), job)
    return job


def recording_size(recording):
    """Expected transfer size from a listing recording dict, or None."""
    if isinstance(recording.get("size"), int):
        return recording["size"]
    resources = recording.get("resources") or []
    sizes = [
        r.get("cleartext_size") or r.get("size")
        for r in resources
        if isinstance(r, dict)
    ]
    sizes = [s for s in sizes if isinstance(s, int) and s > 0]
    return max(sizes) if sizes else None


def list_jobs(layout):
    """All jobs across state dirs, oldest first.  Corrupt files surface
    as error entries instead of being hidden or overwritten."""
    jobs = []
    for state in QUEUE_STATES:
        directory = layout.state_dir(state)
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.json")):
            try:
                job = read_json(path)
                if not isinstance(job, dict) or "id" not in job:
                    raise ValueError("job JSON has no id")
                job["_state_dir"] = state
            except Exception as exc:
                job = {
                    "id": path.stem,
                    "status": "corrupt",
                    "_state_dir": state,
                    "error": str(exc),
                    "recording": {"title": "(読み取れないジョブファイル)"},
                    "created_at": None,
                }
            jobs.append(job)
    jobs.sort(key=lambda j: (j.get("created_at") or "", j.get("id") or ""))
    return jobs


def find_job(layout, job_id):
    for state in QUEUE_STATES:
        path = layout.job_path(state, job_id)
        if path.exists():
            return state, path
    return None, None


def move_job(layout, job_id, from_state, to_state):
    src = layout.job_path(from_state, job_id)
    dst = layout.job_path(to_state, job_id)
    dst.parent.mkdir(parents=True, exist_ok=True)
    os.replace(str(src), str(dst))
    return dst


def update_job(layout, state, job):
    atomic_write_json(layout.job_path(state, job["id"]), job)


# Filename rules duplicated from tools/dtcpip-rescue/rescue.py
# (sanitize_id / sanitize_title / recording_filename).  The worker uses
# them to locate the ".partial" file rescue.py is writing, for progress.
# Keep in sync with rescue.py.

def sanitize_title(title):
    title = title.translate(str.maketrans(dict.fromkeys('/\\:*?"<>|\r\n\t', "_")))
    title = title.encode("utf-8")[:200].decode("utf-8", errors="ignore").rstrip(" .")
    return title or "recording"


def sanitize_id(object_id):
    return "".join(
        char if char.isalnum() or char in "-_" else "_" for char in object_id
    )


def recording_filename(recording):
    content_id = recording.get("content_id") or recording["id"]
    return "%s-%s.ts" % (sanitize_id(content_id), sanitize_title(recording["title"]))


def partial_filename(recording):
    return ".%s.partial" % recording_filename(recording)


def wait_for_file(path, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if Path(path).exists():
            return True
        time.sleep(0.05)
    return Path(path).exists()
