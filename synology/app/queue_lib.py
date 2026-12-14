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
VERSION = "0.5.1"

QUEUE_STATES = ("queued", "running", "done", "failed")

DEFAULT_SETTINGS = {
    "share_name": DEFAULT_SHARE_NAME,
    # Subfolder inside the shared folder ("" = share root).  The
    # install wizard presets this to the installing user's name
    # when the default destination is homes/<username>.
    "share_subdir": "",
    "port": DEFAULT_PORT,
    "nasne_host": "",
    "concurrency": 1,
    "fix_default": False,
    "timeout_sec": 0,
    "debug_mode": False,
}


def now_iso():
    return datetime.now().isoformat(timespec="seconds")


def append_event_log(layout, message):
    """Append one timestamped event line to the manager log.

    The Web UI log view tails var/manager.log, which the start
    script also redirects manager stdout/stderr into.  Workers run
    with stdout/stderr discarded, so job events from both manager
    and worker go through here (O_APPEND, one line per event).
    Falls back to manager.fallback.log when manager.log is not
    writable (previous package user's file).  Never raises:
    logging must not break queue operation.  Callers must never
    pass credential values.
    """
    line = "%s %s\n" % (
        now_iso(), " ".join(str(message).splitlines()))
    for name in ("manager.log", "manager.fallback.log"):
        try:
            fd = os.open(str(layout.var / name),
                         os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        except OSError:
            continue
        try:
            os.write(fd, line.encode("utf-8", errors="replace"))
        except OSError:
            pass
        finally:
            os.close(fd)
        return


def job_label(job):
    """Short human label for log lines: title, source, fix flag."""
    recording = job.get("recording") or {}
    title = recording.get("title") or "(無題)"
    parts = ["「%s」" % title]
    server = job.get("server") if isinstance(job.get("server"), dict) else {}
    name = server.get("friendly_name") or server.get("name") or ""
    host = (job.get("host") or "").strip()
    if name and host:
        parts.append("nasne=%s (%s)" % (name, host))
    elif name or host:
        parts.append("nasne=%s" % (name or host))
    options = job.get("options") or {}
    parts.append("変換=%s" % ("有効" if options.get("fix") else "なし"))
    return " ".join(parts)


def format_bytes(num):
    if not isinstance(num, (int, float)) or num < 0:
        return "-"
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024 or unit == "GB":
            return ("%.0f %s" % (num, unit)) if unit == "B" else (
                "%.1f %s" % (num, unit))
        num /= 1024.0


def format_duration(seconds):
    seconds = max(0, int(round(seconds)))
    if seconds < 60:
        return "%d秒" % seconds
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return "%d分%d秒" % (minutes, sec)
    hours, minutes = divmod(minutes, 60)
    return "%d時間%d分" % (hours, minutes)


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
        """Best effort: a directory owned by a previous package
        user may refuse creation/writes.  Never raise here; the
        manager must still start so the Web UI can explain the
        situation.  Returns the list of paths that failed."""
        failed = []
        dirs = [self.state_dir(state) for state in QUEUE_STATES]
        dirs += [self.logs_dir, self.listing_out_dir,
                 self.engine_data_dir]
        for directory in dirs:
            try:
                directory.mkdir(parents=True, exist_ok=True)
            except OSError:
                failed.append(str(directory))
        return failed


# ------------------------------------------------- unreadable var/ files
#
# Versions <= 0.1.1 did not declare "username" in conf/privilege,
# so DSM ran the package as its default user and var/ files
# (config, auth hash, credentials.env 0600, queue) may be owned
# by that user.  From 0.1.2 the runtime user is sc-<pkg>; without
# root (DSM 7 rejects unsigned root ctrl-scripts) ownership
# cannot be absorbed by chown.  The recovery contract:
#   - detect files the current user cannot read,
#   - never overwrite or delete them implicitly: before writing
#     a replacement, rename the unreadable file aside as
#     "<name>.unreadable-<timestamp>" in the same directory,
#   - surface the situation in the Web UI and guide
#     re-registration (credentials / password / share name).
# If the old owner was in fact sc-<pkg>, nothing here triggers.

def file_unreadable(path):
    path = Path(path)
    return path.exists() and not os.access(str(path), os.R_OK)


def preserve_unreadable(path):
    """Rename an unreadable file aside; return the new path or
    None when there was nothing to preserve / rename failed.
    The data is kept, never deleted."""
    path = Path(path)
    if not file_unreadable(path):
        return None
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    for suffix in ("", "-%d" % os.getpid()):
        candidate = path.with_name(
            "%s.unreadable-%s%s" % (path.name, stamp, suffix))
        if candidate.exists():
            continue
        try:
            os.rename(str(path), str(candidate))
            return candidate
        except OSError:
            return None
    return None


def var_issues(layout):
    """Unreadable var/ entries for the Web UI diagnosis banner."""
    issues = []
    named = [
        (layout.config_path, "設定 (config.json)"),
        (layout.auth_path, "パスワード (auth.json)"),
        (layout.credentials_path, "資格情報 (credentials.env)"),
        (layout.credentials_meta_path, "資格情報メタ"),
        (layout.listing_path, "録画一覧キャッシュ"),
    ]
    for path, label in named:
        if file_unreadable(path):
            issues.append({"file": path.name, "label": label})
    for state in QUEUE_STATES:
        directory = layout.state_dir(state)
        if directory.is_dir() and not os.access(str(directory), os.R_OK):
            issues.append({"file": "queue/" + state,
                           "label": "キュー (%s)" % state})
            continue
        try:
            paths = sorted(directory.glob("*.json"))
        except OSError:
            continue
        for path in paths:
            if file_unreadable(path):
                issues.append({"file": "queue/%s/%s" % (state, path.name),
                               "label": "ジョブファイル"})
    preserved = []
    try:
        preserved = sorted(
            p.name for p in layout.var.glob("*.unreadable-*"))
    except OSError:
        pass
    var_writable = layout.var.is_dir() \
        and os.access(str(layout.var), os.W_OK)
    # var/ is a symlink (/var/packages/<pkg>/var ->
    # /volumeX/@appdata/<pkg>); chown -R on the symlink path does
    # not traverse into it, so guidance must name the real path.
    var_real = os.path.realpath(str(layout.var))
    try:
        import pwd
        run_user = pwd.getpwuid(os.geteuid()).pw_name
    except Exception:
        run_user = "sc-nasne-rescue"
    chown_command = None
    if issues or not var_writable:
        chown_command = ("sudo chown -R %s:%s %s"
                         % (run_user, run_user, var_real))
    return {
        "unreadable": issues,
        "preserved": preserved,
        "var_writable": var_writable,
        "var_realpath": var_real,
        "run_user": run_user,
        "chown_command": chown_command,
    }


# ---------------------------------------------------------------- settings

def load_settings(layout):
    settings = dict(DEFAULT_SETTINGS)
    if layout.config_path.exists():
        try:
            stored = read_json(layout.config_path)
        except PermissionError:
            # Owned by a previous package user; fall back to
            # defaults (the file itself is preserved aside on
            # the next save, see preserve_unreadable).
            return settings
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
    if "share_subdir" in update:
        value = str(update["share_subdir"]).strip().strip("/")
        parts = value.split("/") if value else []
        if any(part in ("", ".", "..") for part in parts) \
                or "\\" in value:
            raise ValueError("share_subdir が不正です")
        cleaned["share_subdir"] = value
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
    if "debug_mode" in update:
        cleaned["debug_mode"] = bool(update["debug_mode"])
    if "timeout_sec" in update:
        timeout = int(update["timeout_sec"])
        if timeout < 0:
            raise ValueError("timeout_sec は 0 以上で指定してください")
        cleaned["timeout_sec"] = timeout
    return cleaned


def save_settings(layout, update):
    settings = load_settings(layout)
    settings.update(validate_settings(update))
    preserve_unreadable(layout.config_path)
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
    try:
        record = read_json(layout.auth_path)
    except PermissionError:
        # Previous package user's auth hash: unreadable, so the
        # Web UI offers first-run password setup again.  The old
        # file is preserved aside when the new password is saved.
        return None
    return record if isinstance(record, dict) and "hash_hex" in record else None


def save_auth(layout, password):
    preserve_unreadable(layout.auth_path)
    atomic_write_json(layout.auth_path, hash_password(password), mode=0o600)


# --------------------------------------------------------------------- jobs

def new_job_id():
    return "%s-%s" % (datetime.now().strftime("%Y%m%d%H%M%S"), secrets.token_hex(4))


def create_job(layout, recording, fix=False, force=False,
               host="", server=None):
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
        # Target unit pinned at enqueue time (multiple nasne on
        # one LAN): the worker connects to this host, not to
        # whatever discovery/settings would pick later.  Empty
        # host keeps the legacy discovery/settings behaviour.
        "host": (host or "").strip(),
        "server": server or None,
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
