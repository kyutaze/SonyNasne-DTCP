#!/usr/bin/env python3
"""Resident manager for the nasne rescue Synology package.

Responsibilities:
  - Web UI + JSON API (stdlib http.server, own password authentication)
  - File-queue supervision: claim queued jobs, spawn one worker process
    per job (worker.py), reap them, recover interrupted jobs on startup
  - Recording listing via rescue.py list (no credentials needed)
  - Credential registration: values arrive once over the Web UI, are
    written to var/credentials.env (0600) and never read back or shown;
    only presence and lengths (recorded at registration) are reported.
    The manager only ever passes the file *path* to the worker.

Stdlib only, Python 3.8+.  Paths come from the environment set by
scripts/start-stop-status (NASNE_RESCUE_VAR / _TARGET / _SHARE), with
DSM-layout fallbacks derived from this file's location.
"""

import argparse
import json
import os
import pwd
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

sys.path.insert(0, str(Path(__file__).resolve().parent))
import queue_lib
from queue_lib import Layout, now_iso

APP_DIR = Path(__file__).resolve().parent
MAX_ATTEMPTS = 3
SESSION_TTL_SEC = 12 * 3600
LISTING_TIMEOUT_SEC = 180

CREDENTIAL_ENV_KEYS = ("PYDTCPIP_CERTIFICATE", "PYDTCPIP_PRIVATE_KEY")


def parse_credentials_env(text):
    """Extract the known keys from credentials.env text.

    Tolerates comments, blank lines, an ``export`` prefix and
    single/double quotes around values, like the torne mobile HB
    import.  Unknown keys are ignored.
    """
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        if key not in CREDENTIAL_ENV_KEYS:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


ENGINE_MODULES = [
    "pydtcpip", "aiohttp", "cryptography", "ecdsa", "ifaddr",
    "pydantic", "pydantic_settings", "rich", "typer",
]


def default_paths():
    target = Path(os.environ.get("NASNE_RESCUE_TARGET") or APP_DIR.parent)
    var = os.environ.get("NASNE_RESCUE_VAR")
    if not var:
        # DSM layout: <pkg>/target/app/manager.py, var is <pkg>/var
        var = str(target.parent / "var")
    share = os.environ.get("NASNE_RESCUE_SHARE")  # may be None: derive
    return Path(var), target, (Path(share) if share else None)


# UI polling endpoints: logging every poll floods manager.log and
# buries job events (a job-start line was pushed out of the log
# view's tail this way), so they are never recorded, debug mode
# included.
POLLING_PATHS = ("/api/jobs", "/api/log", "/api/status")


def should_log_access(manager, method, path):
    if method == "GET" and path in POLLING_PATHS:
        return False
    return True


class Manager(object):
    def __init__(self, var_dir, target_dir, share_dir=None):
        self.layout = Layout(var_dir)
        self.target_dir = Path(target_dir)
        self.share_override = Path(share_dir) if share_dir else None
        self.layout.ensure_dirs()
        self.sessions = {}  # token -> expiry epoch
        self.workers = {}   # job_id -> subprocess.Popen
        self.lock = threading.Lock()
        self.listing_lock = threading.Lock()
        self.stopping = threading.Event()

    def event(self, message):
        queue_lib.append_event_log(self.layout, message)

    # -------------------------------------------------------------- paths

    def settings(self):
        return queue_lib.load_settings(self.layout)

    def share_dir(self):
        if self.share_override is not None:
            return self.share_override
        share_name = self.settings().get("share_name") or queue_lib.DEFAULT_SHARE_NAME
        # DSM data-share symlink: /var/packages/<pkg>/shares/<name>.
        # SYNOPKG_PKGDEST resolves to /volumeX/@appstore/<pkg>, so
        # deriving shares/ from target_dir.parent is wrong on DSM;
        # the canonical symlink root must be used instead.
        shares_root = os.environ.get("NASNE_RESCUE_SHARES")
        if shares_root:
            return Path(shares_root) / share_name
        canonical = Path("/var/packages") / queue_lib.PACKAGE_NAME / "shares"
        if canonical.parent.exists():
            return canonical / share_name
        return self.target_dir.parent / "shares" / share_name

    def share_status(self):
        """Destination share state for the UI.

        Includes the resolved real path (the data-share symlink
        target, e.g. /volume2/DTV) and the actual runtime user, so
        a permission problem can be diagnosed from the UI alone:
        the manual fix is granting that user read/write on the
        shared folder in DSM.
        """
        share = self.share_dir()
        try:
            run_user = pwd.getpwuid(os.geteuid()).pw_name
        except Exception:
            run_user = "uid=%d" % os.geteuid()
        return {
            "share_dir": str(share),
            "share_realpath": os.path.realpath(str(share)),
            "share_name": self.settings().get("share_name"),
            "share_exists": share.is_dir(),
            # Judge by whether rescue output can actually be
            # written there, not by a bare existence check on
            # a possibly mis-derived path.
            "share_writable": share.is_dir()
            and os.access(str(share), os.W_OK),
            "run_user": run_user,
            "package_user": "sc-" + queue_lib.PACKAGE_NAME,
        }

    def bundled_python(self):
        candidate = self.target_dir / "python" / "bin" / "python3"
        return candidate if candidate.exists() else None

    def engine_status(self):
        python = self.bundled_python()
        missing = []
        if python is None:
            missing.append("python (同梱 Python ツリーなし)")
            return {"ready": False, "python": None, "missing": missing}
        site_packages = list(
            (self.target_dir / "python" / "lib").glob("python3.*/site-packages")
        )
        if not site_packages:
            missing.extend(ENGINE_MODULES)
        else:
            sp = site_packages[0]
            for module in ENGINE_MODULES:
                if not (sp / module).exists() and not list(
                    sp.glob(module + "*.so")
                ):
                    missing.append(module)
        return {
            "ready": not missing,
            "python": str(python),
            "missing": missing,
        }

    # -------------------------------------------------------- queue runner

    def recover_on_startup(self):
        """Jobs left in running/ by a previous manager/worker death.

        Finalized jobs (status done/failed/cancelled) are just renamed.
        Interrupted jobs go back to queued/ until MAX_ATTEMPTS, then
        failed/.  rescue.py skips already-fetched recordings via its
        manifest, so re-running a job is safe.
        """
        running_dir = self.layout.state_dir("running")
        for path in sorted(running_dir.glob("*.json")):
            try:
                job = queue_lib.read_json(path)
            except Exception:
                continue  # corrupt: leave in place, surfaced via API
            status = job.get("status")
            if status == "done":
                queue_lib.move_job(self.layout, job["id"], "running", "done")
            elif status in ("failed", "cancelled"):
                queue_lib.move_job(self.layout, job["id"], "running", "failed")
            elif int(job.get("attempts") or 0) >= MAX_ATTEMPTS:
                job["status"] = "failed"
                job["error"] = "中断が繰り返されたため失敗として扱いました"
                job["finished_at"] = now_iso()
                queue_lib.update_job(self.layout, "running", job)
                queue_lib.move_job(self.layout, job["id"], "running", "failed")
                self.event("ジョブ失敗 (起動時復旧): %s 中断が繰り返されたため"
                           % queue_lib.job_label(job))
            else:
                job["status"] = "queued"
                job["error"] = "前回の中断から再キューしました"
                queue_lib.update_job(self.layout, "running", job)
                queue_lib.move_job(self.layout, job["id"], "running", "queued")
                self.event("ジョブ再キュー (起動時復旧): %s"
                           % queue_lib.job_label(job))

    def runner_loop(self):
        while not self.stopping.wait(1.0):
            try:
                self.reap_workers()
                self.claim_jobs()
            except Exception as exc:  # keep the resident alive
                self.event("キュー監視エラー: %s" % exc)

    def reap_workers(self):
        with self.lock:
            finished = [
                job_id for job_id, proc in self.workers.items()
                if proc.poll() is not None
            ]
            procs = {job_id: self.workers.pop(job_id) for job_id in finished}
        for job_id, proc in procs.items():
            state, path = queue_lib.find_job(self.layout, job_id)
            if state == "running":
                # Worker died without finalizing (e.g. SIGKILL).
                try:
                    job = queue_lib.read_json(path)
                except Exception:
                    continue
                if job.get("status") in ("done",):
                    queue_lib.move_job(self.layout, job_id, "running", "done")
                elif job.get("status") in ("failed", "cancelled"):
                    queue_lib.move_job(self.layout, job_id, "running", "failed")
                elif int(job.get("attempts") or 0) >= MAX_ATTEMPTS:
                    job["status"] = "failed"
                    job["error"] = "ワーカーが異常終了しました (exit %s)" % proc.returncode
                    job["finished_at"] = now_iso()
                    queue_lib.update_job(self.layout, "running", job)
                    queue_lib.move_job(self.layout, job_id, "running", "failed")
                    self.event("ジョブ失敗: %s ワーカー異常終了 (exit %s)"
                               % (queue_lib.job_label(job), proc.returncode))
                else:
                    job["status"] = "queued"
                    job["error"] = "ワーカー異常終了のため再キューしました"
                    queue_lib.update_job(self.layout, "running", job)
                    queue_lib.move_job(self.layout, job_id, "running", "queued")
                    self.event("ジョブ再キュー: %s ワーカー異常終了 (exit %s)"
                               % (queue_lib.job_label(job), proc.returncode))

    def claim_jobs(self):
        concurrency = int(self.settings().get("concurrency") or 1)
        with self.lock:
            active = len(self.workers)
        if active >= concurrency:
            return
        queued_dir = self.layout.state_dir("queued")
        candidates = []
        for path in sorted(queued_dir.glob("*.json")):
            try:
                job = queue_lib.read_json(path)
            except Exception:
                continue
            candidates.append((job.get("created_at") or "", job["id"]))
        candidates.sort()
        for _, job_id in candidates[: concurrency - active]:
            self.start_worker(job_id)

    def start_worker(self, job_id):
        try:
            queue_lib.move_job(self.layout, job_id, "queued", "running")
        except OSError:
            return  # claimed or deleted meanwhile
        python = self.bundled_python() or Path(sys.executable)
        command = [
            str(python),
            str(APP_DIR / "worker.py"),
            "--var", str(self.layout.var),
            "--job-id", job_id,
            "--target", str(self.target_dir),
            "--share", str(self.share_dir()),
        ]
        env = self.child_env()
        proc = subprocess.Popen(
            command, env=env, start_new_session=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        with self.lock:
            self.workers[job_id] = proc
        try:
            job = queue_lib.read_json(
                self.layout.queue_dir / "running" / (job_id + ".json"))
        except Exception:
            job = {}
        host = (job.get("host")
                or self.settings().get("nasne_host") or "").strip()
        self.event(
            "ジョブ開始: %s 試行=%d サイズ=%s%s" % (
                queue_lib.job_label(job),
                int(job.get("attempts") or 0) + 1,
                queue_lib.format_bytes(
                    (job.get("progress") or {}).get("bytes_total")),
                "" if job.get("host") or not host
                else " nasne=%s (設定)" % host))

    def child_env(self):
        env = dict(os.environ)
        env["PYTHONUTF8"] = "1"
        python_lib = self.target_dir / "python" / "lib"
        if python_lib.is_dir():
            existing = env.get("LD_LIBRARY_PATH")
            env["LD_LIBRARY_PATH"] = str(python_lib) + (
                os.pathsep + existing if existing else ""
            )
        return env

    def cancel_job(self, job_id):
        with self.lock:
            proc = self.workers.get(job_id)
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except OSError:
                pass
            state, path = queue_lib.find_job(self.layout, job_id)
            label = job_id
            if path is not None:
                try:
                    label = queue_lib.job_label(queue_lib.read_json(path))
                except Exception:
                    pass
            self.event("ジョブキャンセル要求: %s" % label)
            return True
        return False

    # ------------------------------------------------------------- listing

    def fetch_listing(self, host_override=None):
        """Run rescue.py list; cache and return the listing dict."""
        with self.listing_lock:
            self.layout.listing_out_dir.mkdir(parents=True, exist_ok=True)
            settings = self.settings()
            host = (host_override if host_override is not None
                    else settings.get("nasne_host") or "").strip()
            override = os.environ.get("NASNE_RESCUE_RESCUE_CMD")
            args = ["list"]
            args += [
                "--credentials", str(self.layout.credentials_path),
                "--data-dir", str(self.layout.engine_data_dir),
                # Listing (incl. nasne auto-discovery) must work
                # even when the destination share is not writable
                # yet; rescue.py creates out/listings/ under
                # --out-dir, so point it at var/, not the share.
                "--out-dir", str(self.layout.listing_out_dir),
                "--logs-dir", str(self.layout.logs_dir),
            ]
            if host:
                args += ["--host", host]
            if override:
                command = json.loads(override) + args
                env = self.child_env()
            else:
                python = self.bundled_python()
                if python is None:
                    raise RuntimeError(
                        "同梱 Python がありません (骨格パッケージ)。救出エンジンを含む .spk が必要です"
                    )
                command = [str(python), str(APP_DIR / "rescue" / "rescue.py")] + args
                env = self.child_env()
                for key in list(env):
                    if key.startswith("PYDTCPIP_"):
                        del env[key]
                env["PYDTCPIP_PYTHON"] = str(python)
                wrapper = self.target_dir / "bin" / "pydtcpip"
                if wrapper.exists():
                    env["PYDTCPIP_BIN"] = str(wrapper)
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            proc = subprocess.run(
                command, capture_output=True, env=env,
                timeout=LISTING_TIMEOUT_SEC,
            )
            stdout = proc.stdout.decode("utf-8", errors="replace")
            stderr = proc.stderr.decode("utf-8", errors="replace")
            if proc.returncode != 0:
                lines = [l for l in stderr.strip().splitlines() if l.strip()]
                raise RuntimeError(
                    lines[-1] if lines else "一覧取得に失敗しました (exit %s)" % proc.returncode
                )
            listing = json.loads(stdout)
            server = listing.get("server") or {}
            self.event("録画一覧取得: %d件 nasne=%s"
                       % (len(listing.get("recordings") or []),
                          server.get("friendly_name") or host or "自動発見"))
            listing["_fetched_at"] = now_iso()
            listing["_host"] = host
            queue_lib.atomic_write_json(self.layout.listing_path, listing)
            return listing

    def discover_servers(self):
        """Run rescue.py discover; return {'servers': [...]}.

        Lets the UI list every nasne on the LAN so the user can
        pick the target unit when several are present.
        """
        with self.listing_lock:
            self.layout.listing_out_dir.mkdir(parents=True, exist_ok=True)
            override = os.environ.get("NASNE_RESCUE_RESCUE_CMD")
            args = [
                "discover",
                "--credentials", str(self.layout.credentials_path),
                "--data-dir", str(self.layout.engine_data_dir),
                "--out-dir", str(self.layout.listing_out_dir),
                "--logs-dir", str(self.layout.logs_dir),
            ]
            if override:
                command = json.loads(override) + args
                env = self.child_env()
            else:
                python = self.bundled_python()
                if python is None:
                    raise RuntimeError(
                        "同梱 Python がありません (骨格パッケージ)。救出エンジンを含む .spk が必要です"
                    )
                command = [str(python), str(APP_DIR / "rescue" / "rescue.py")] + args
                env = self.child_env()
                for key in list(env):
                    if key.startswith("PYDTCPIP_"):
                        del env[key]
                env["PYDTCPIP_PYTHON"] = str(python)
                wrapper = self.target_dir / "bin" / "pydtcpip"
                if wrapper.exists():
                    env["PYDTCPIP_BIN"] = str(wrapper)
            env["PYTHONUTF8"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            proc = subprocess.run(
                command, capture_output=True, env=env,
                timeout=LISTING_TIMEOUT_SEC,
            )
            stdout = proc.stdout.decode("utf-8", errors="replace")
            stderr = proc.stderr.decode("utf-8", errors="replace")
            if proc.returncode != 0:
                lines = [l for l in stderr.strip().splitlines() if l.strip()]
                raise RuntimeError(
                    lines[-1] if lines else "nasne の発見に失敗しました (exit %s)" % proc.returncode
                )
            result = json.loads(stdout)
            names = [s.get("friendly_name") or s.get("host") or "?"
                     for s in result.get("servers") or []]
            self.event("nasne 発見: %d台 (%s)"
                       % (len(names), ", ".join(names) or "なし"))
            return result

    def cached_listing(self):
        if self.layout.listing_path.exists():
            try:
                return queue_lib.read_json(self.layout.listing_path)
            except Exception:
                return None
        return None

    # --------------------------------------------------------- credentials

    def credentials_status(self):
        present = self.layout.credentials_path.exists()
        status = {"present": present, "certificate_len": None, "private_key_len": None,
                  "unreadable": queue_lib.file_unreadable(
                      self.layout.credentials_path)}
        if present and self.layout.credentials_meta_path.exists():
            try:
                meta = queue_lib.read_json(self.layout.credentials_meta_path)
                status["certificate_len"] = meta.get("certificate_len")
                status["private_key_len"] = meta.get("private_key_len")
                status["registered_at"] = meta.get("registered_at")
            except Exception:
                pass
        return status

    def register_credentials(self, certificate, private_key):
        cert = re.sub(r"\s+", "", certificate or "")
        key = re.sub(r"\s+", "", private_key or "")
        for label, value in (("証明書", cert), ("秘密鍵", key)):
            if not value:
                raise ValueError("%sが空です" % label)
            if len(value) % 2 != 0 or not re.fullmatch(r"[0-9a-fA-F]+", value):
                raise ValueError("%sは偶数桁の hex 文字列で入力してください" % label)
        body = (
            "# pydtcpip credentials (registered via Web UI)\n"
            "PYDTCPIP_CERTIFICATE=%s\n"
            "PYDTCPIP_PRIVATE_KEY=%s\n" % (cert, key)
        )
        # A previous package user's credentials.env is unreadable
        # and must not be silently overwritten: keep it aside.
        queue_lib.preserve_unreadable(self.layout.credentials_path)
        queue_lib.preserve_unreadable(self.layout.credentials_meta_path)
        queue_lib.atomic_write_bytes(
            self.layout.credentials_path, body.encode("utf-8"), mode=0o600
        )
        # Lengths only; values are never read back.
        queue_lib.atomic_write_json(
            self.layout.credentials_meta_path,
            {
                "certificate_len": len(cert),
                "private_key_len": len(key),
                "registered_at": now_iso(),
            },
            mode=0o600,
        )
        return self.credentials_status()

    def register_credentials_from_env_file(self, filename, raw):
        """Import credentials from an uploaded credentials.env file.

        Only the two known keys are taken; anything else in the file
        is ignored.  A malformed file or a missing key raises
        ValueError before anything is written, so an existing
        registration is never clobbered.  Only the file name and
        size are logged, never its contents.
        """
        safe_name = Path(filename or "credentials.env").name
        self.event("資格情報ファイル読み込み: name=%s size=%d"
                   % (safe_name, len(raw)))
        if len(raw) > 65536:
            raise ValueError("ファイルが大きすぎます (64 KiB 以下にしてください)")
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise ValueError("credentials.env として読めません (UTF-8 テキストではありません)")
        values = parse_credentials_env(text)
        missing = [key for key in CREDENTIAL_ENV_KEYS if not values.get(key)]
        if missing:
            raise ValueError(
                "ファイルに %s がありません" % " / ".join(missing))
        status = self.register_credentials(
            values["PYDTCPIP_CERTIFICATE"],
            values["PYDTCPIP_PRIVATE_KEY"])
        self.event("資格情報登録完了")
        return status

    def log_tail(self, max_lines=200):
        """Tail of the manager log file for the Web UI log view.

        The start script redirects manager stdout/stderr to
        var/manager.log (manager.fallback.log when that file is not
        writable); the same file remains the on-disk record, this
        only reads its tail.  Per-job logs live in var/logs/.
        """
        candidates = [self.layout.var / "manager.log",
                      self.layout.var / "manager.fallback.log"]
        for path in candidates:
            try:
                raw = path.read_bytes()
            except OSError:
                continue
            text = raw[-262144:].decode("utf-8", errors="replace")
            lines = text.splitlines()
            return {"file": str(path), "lines": lines[-max_lines:]}
        return {"file": str(candidates[0]), "lines": []}

    def delete_credentials(self):
        for path in (self.layout.credentials_path,
                     self.layout.credentials_meta_path):
            try:
                path.unlink()
            except OSError:
                pass
        self.event("資格情報削除")
        return self.credentials_status()

    # ---------------------------------------------------------------- auth

    def auth_configured(self):
        return queue_lib.load_auth(self.layout) is not None

    def check_password(self, password):
        record = queue_lib.load_auth(self.layout)
        if record is None:
            return False
        return queue_lib.verify_password(record, password or "")

    def new_session(self):
        token = secrets.token_urlsafe(32)
        with self.lock:
            self.sessions[token] = time.time() + SESSION_TTL_SEC
        return token

    def session_valid(self, token):
        if not token:
            return False
        with self.lock:
            expiry = self.sessions.get(token)
            if expiry is None:
                return False
            if expiry < time.time():
                del self.sessions[token]
                return False
            return True

    def drop_session(self, token):
        with self.lock:
            self.sessions.pop(token, None)


# --------------------------------------------------------------------- HTTP

def make_handler(manager):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "nasne-rescue"

        def log_message(self, fmt, *args):
            # args: (requestline, status, size).  Polling GETs are
            # never recorded, so job events stay visible in the
            # log view.
            requestline = str(args[0]) if args else ""
            parts = requestline.split(" ")
            method = parts[0] if parts else ""
            path = urlparse(parts[1]).path if len(parts) > 1 else ""
            if not should_log_access(manager, method, path):
                return
            sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

        # ------------------------------------------------------ helpers

        def send_json(self, obj, status=200, extra_headers=None):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for key, value in (extra_headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def send_error_json(self, message, status=400):
            self.send_json({"error": message}, status=status)

        def read_body_json(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def session_token(self):
            cookie = self.headers.get("Cookie") or ""
            for part in cookie.split(";"):
                name, _, value = part.strip().partition("=")
                if name == "nasne_rescue_session":
                    return value
            return None

        def require_auth(self):
            if manager.session_valid(self.session_token()):
                return True
            self.send_error_json("ログインが必要です", status=401)
            return False

        def require_csrf_header(self):
            # SameSite=Strict cookie + custom header on mutations.
            if self.headers.get("X-Requested-With") == "nasne-rescue":
                return True
            self.send_error_json("不正なリクエストです", status=403)
            return False

        # ---------------------------------------------------------- GET

        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                if path in ("/", "/index.html"):
                    return self.serve_ui()
                if path == "/api/status":
                    return self.api_status()
                if path == "/api/jobs":
                    if self.require_auth():
                        return self.send_json(
                            {"jobs": queue_lib.list_jobs(manager.layout)}
                        )
                    return
                if path == "/api/recordings":
                    if not self.require_auth():
                        return
                    query = parse_qs(parsed.query)
                    if query.get("cached", ["0"])[0] == "1":
                        listing = manager.cached_listing()
                        if listing is None:
                            return self.send_error_json(
                                "キャッシュされた一覧がありません", status=404
                            )
                        return self.send_json(listing)
                    host = query.get("host", [None])[0]
                    try:
                        return self.send_json(manager.fetch_listing(host))
                    except Exception as exc:
                        return self.send_error_json(str(exc), status=502)
                if path == "/api/servers":
                    if not self.require_auth():
                        return
                    try:
                        return self.send_json(manager.discover_servers())
                    except Exception as exc:
                        return self.send_error_json(str(exc), status=502)
                if path == "/api/credentials":
                    if self.require_auth():
                        return self.send_json(manager.credentials_status())
                    return
                if path == "/api/settings":
                    if self.require_auth():
                        return self.send_json(manager.settings())
                    return
                if path == "/api/log":
                    if self.require_auth():
                        return self.send_json(manager.log_tail())
                    return
                return self.send_error_json("not found", status=404)
            except BrokenPipeError:
                pass
            except Exception as exc:
                try:
                    self.send_error_json("内部エラー: %s" % exc, status=500)
                except Exception:
                    pass

        def serve_ui(self):
            ui_path = APP_DIR / "ui.html"
            body = ui_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def api_status(self):
            authed = manager.session_valid(self.session_token())
            status = {
                "package": queue_lib.PACKAGE_NAME,
                "version": queue_lib.VERSION,
                "auth_configured": manager.auth_configured(),
                "authenticated": authed,
            }
            if authed:
                jobs = queue_lib.list_jobs(manager.layout)
                counts = {}
                for job in jobs:
                    counts[job.get("status")] = counts.get(job.get("status"), 0) + 1
                status.update({
                    "engine": manager.engine_status(),
                    "credentials": manager.credentials_status(),
                    "job_counts": counts,
                    "settings": manager.settings(),
                    "var": queue_lib.var_issues(manager.layout),
                })
                status.update(manager.share_status())
            return self.send_json(status)

        # --------------------------------------------------------- POST

        def do_POST(self):
            path = urlparse(self.path).path
            try:
                if not self.require_csrf_header():
                    return
                if path == "/api/credentials/file":
                    if not self.require_auth():
                        return
                    return self.api_credentials_file()
                body = self.read_body_json()
                if path == "/api/setup":
                    return self.api_setup(body)
                if path == "/api/login":
                    return self.api_login(body)
                if path == "/api/logout":
                    manager.drop_session(self.session_token())
                    return self.send_json({"ok": True})
                if not self.require_auth():
                    return
                if path == "/api/password":
                    return self.api_password(body)
                if path == "/api/jobs":
                    return self.api_create_jobs(body)
                if path == "/api/settings":
                    try:
                        settings = queue_lib.save_settings(manager.layout, body)
                    except (ValueError, TypeError) as exc:
                        return self.send_error_json(str(exc))
                    manager.event(
                        "設定変更: 保存先=%s 同時実行=%s 変換既定=%s "
                        "デバッグ=%s" % (
                            settings.get("share_name"),
                            settings.get("concurrency"),
                            "有効" if settings.get("fix_default") else "なし",
                            "有効" if settings.get("debug_mode") else "無効"))
                    return self.send_json(settings)
                match = re.fullmatch(r"/api/jobs/([A-Za-z0-9-]+)/retry", path)
                if match:
                    return self.api_retry_job(match.group(1))
                return self.send_error_json("not found", status=404)
            except BrokenPipeError:
                pass
            except Exception as exc:
                try:
                    self.send_error_json("内部エラー: %s" % exc, status=500)
                except Exception:
                    pass

        def api_setup(self, body):
            if manager.auth_configured():
                return self.send_error_json(
                    "パスワードは設定済みです", status=409
                )
            password = body.get("password") or ""
            if len(password) < 8:
                return self.send_error_json(
                    "パスワードは 8 文字以上にしてください"
                )
            queue_lib.save_auth(manager.layout, password)
            return self.login_response()

        def api_login(self, body):
            if not manager.auth_configured():
                return self.send_error_json(
                    "先にパスワードを設定してください", status=409
                )
            if not manager.check_password(body.get("password")):
                time.sleep(0.5)
                return self.send_error_json(
                    "パスワードが違います", status=401
                )
            return self.login_response()

        def login_response(self):
            token = manager.new_session()
            cookie = (
                "nasne_rescue_session=%s; Path=/; HttpOnly; "
                "SameSite=Strict; Max-Age=%d" % (token, SESSION_TTL_SEC)
            )
            return self.send_json(
                {"ok": True}, extra_headers={"Set-Cookie": cookie}
            )

        def api_password(self, body):
            if not manager.check_password(body.get("current")):
                return self.send_error_json(
                    "現在のパスワードが違います", status=401
                )
            new_password = body.get("new") or ""
            if len(new_password) < 8:
                return self.send_error_json(
                    "パスワードは 8 文字以上にしてください"
                )
            queue_lib.save_auth(manager.layout, new_password)
            return self.send_json({"ok": True})

        def api_credentials_file(self):
            # Raw credentials.env upload; the file name travels in a
            # header (percent-encoded) and only name/size are logged.
            from urllib.parse import unquote
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return self.send_error_json("ファイルが空です")
            if length > 65536:
                return self.send_error_json(
                    "ファイルが大きすぎます (64 KiB 以下にしてください)")
            raw = self.rfile.read(length)
            filename = unquote(self.headers.get("X-Filename") or "")
            try:
                status = manager.register_credentials_from_env_file(
                    filename, raw)
            except ValueError as exc:
                return self.send_error_json(str(exc))
            return self.send_json(status)

        def api_create_jobs(self, body):
            recordings = body.get("recordings") or []
            if not recordings:
                return self.send_error_json("録画が選択されていません")
            settings = manager.settings()
            fix = body.get("fix")
            if fix is None:
                fix = settings.get("fix_default", False)
            # Pin the target unit into each job: explicit body
            # host/server wins, else the unit the cached listing
            # came from.  Empty keeps discovery at fetch time.
            host = (body.get("host") or "").strip()
            server = body.get("server") if isinstance(
                body.get("server"), dict) else None
            if not host:
                listing = manager.cached_listing() or {}
                host = (listing.get("_host") or "").strip()
                if not server and isinstance(listing.get("server"), dict):
                    server = listing["server"]
                if not host and server:
                    host = (server.get("host") or "").strip()
            created = []
            for recording in recordings:
                if not recording.get("content_id") and not recording.get("id"):
                    return self.send_error_json("録画 ID がありません")
                job = queue_lib.create_job(
                    manager.layout, recording,
                    fix=bool(fix), force=bool(body.get("force")),
                    host=host, server=server,
                )
                manager.event("ジョブ追加: %s サイズ=%s" % (
                    queue_lib.job_label(job),
                    queue_lib.format_bytes(
                        (job.get("progress") or {}).get("bytes_total"))))
                created.append(job["id"])
            return self.send_json({"created": created})

        def api_retry_job(self, job_id):
            state, path = queue_lib.find_job(manager.layout, job_id)
            if state is None:
                return self.send_error_json("ジョブがありません", status=404)
            if state != "failed":
                return self.send_error_json(
                    "失敗したジョブだけ再実行できます", status=409
                )
            job = queue_lib.read_json(path)
            job["status"] = "queued"
            job["error"] = None
            job["attempts"] = 0
            queue_lib.update_job(manager.layout, "failed", job)
            queue_lib.move_job(manager.layout, job_id, "failed", "queued")
            manager.event("ジョブ再試行: %s" % queue_lib.job_label(job))
            return self.send_json({"ok": True})

        # ------------------------------------------------------- DELETE

        def do_DELETE(self):
            path = urlparse(self.path).path
            try:
                if not self.require_csrf_header():
                    return
                if not self.require_auth():
                    return
                if path == "/api/credentials":
                    return self.send_json(manager.delete_credentials())
                match = re.fullmatch(r"/api/jobs/([A-Za-z0-9-]+)", path)
                if match:
                    return self.api_delete_job(match.group(1))
                return self.send_error_json("not found", status=404)
            except BrokenPipeError:
                pass
            except Exception as exc:
                try:
                    self.send_error_json("内部エラー: %s" % exc, status=500)
                except Exception:
                    pass

        def api_delete_job(self, job_id):
            state, path = queue_lib.find_job(manager.layout, job_id)
            if state is None:
                return self.send_error_json("ジョブがありません", status=404)
            if state == "running":
                # Cancel: worker marks the job cancelled and moves it to
                # failed/; the record stays visible for confirmation.
                if manager.cancel_job(job_id):
                    return self.send_json({"ok": True, "cancelling": True})
                return self.send_error_json(
                    "実行中ジョブのワーカーが見つかりません", status=409
                )
            # queued/done/failed: remove the job record only.  Rescued
            # files in the shared folder are never deleted here.
            label = job_id
            try:
                label = queue_lib.job_label(queue_lib.read_json(path))
            except Exception:
                pass
            try:
                path.unlink()
            except OSError as exc:
                return self.send_error_json(str(exc), status=500)
            manager.event("ジョブ削除: %s (状態=%s)" % (label, state))
            return self.send_json({"ok": True})

    return Handler


def main(argv=None):
    parser = argparse.ArgumentParser(description="nasne rescue manager")
    parser.add_argument("--var")
    parser.add_argument("--target")
    parser.add_argument("--share")
    parser.add_argument("--port", type=int)
    parser.add_argument("--bind", default="0.0.0.0")
    args = parser.parse_args(argv)

    var_dir, target_dir, share_dir = default_paths()
    if args.var:
        var_dir = Path(args.var)
    if args.target:
        target_dir = Path(args.target)
    if args.share:
        share_dir = Path(args.share)

    manager = Manager(var_dir, target_dir, share_dir)
    manager.recover_on_startup()

    port = args.port or int(os.environ.get("NASNE_RESCUE_PORT") or 0) \
        or int(manager.settings().get("port") or queue_lib.DEFAULT_PORT)

    runner = threading.Thread(target=manager.runner_loop, daemon=True)
    runner.start()

    server = ThreadingHTTPServer((args.bind, port), make_handler(manager))
    server.daemon_threads = True
    print(
        "nasne-rescue manager listening on %s:%d (var=%s target=%s share=%s)"
        % (args.bind, port, var_dir, target_dir, manager.share_dir()),
        flush=True,
    )

    def on_sigterm(signum, frame):
        manager.stopping.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, on_sigterm)
    signal.signal(signal.SIGINT, on_sigterm)
    try:
        server.serve_forever()
    finally:
        manager.stopping.set()
        with manager.lock:
            procs = list(manager.workers.values())
        for proc in procs:
            if proc.poll() is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except OSError:
                    pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
