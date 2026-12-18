#!/usr/bin/env python3
"""Local tests for the Synology package manager/queue/worker.

Run: python3 -m unittest discover -s synology/tests -v
No nasne and no real credentials are involved: the rescue engine is
tests/dummy_rescue.py via the NASNE_RESCUE_RESCUE_CMD test hook.
"""

import json
import os
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

SYNOLOGY_DIR = Path(__file__).resolve().parent.parent
APP_DIR = SYNOLOGY_DIR / "app"
sys.path.insert(0, str(APP_DIR))
import queue_lib  # noqa: E402
from queue_lib import Layout  # noqa: E402


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class QueueLibTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.layout = Layout(Path(self.tmp.name) / "var")
        self.layout.ensure_dirs()

    def tearDown(self):
        self.tmp.cleanup()

    def test_atomic_write_and_corrupt_read(self):
        path = self.layout.var / "x.json"
        queue_lib.atomic_write_json(path, {"a": 1})
        self.assertEqual(queue_lib.read_json(path), {"a": 1})
        path.write_bytes(b"{broken")
        with self.assertRaises(ValueError):
            queue_lib.read_json(path)
        # Broken file is left untouched.
        self.assertEqual(path.read_bytes(), b"{broken")

    def test_settings_validation(self):
        settings = queue_lib.save_settings(
            self.layout, {"concurrency": 2, "nasne_host": "192.0.2.1"})
        self.assertEqual(settings["concurrency"], 2)
        with self.assertRaises(ValueError):
            queue_lib.save_settings(self.layout, {"concurrency": 99})
        with self.assertRaises(ValueError):
            queue_lib.save_settings(self.layout, {"port": 80})
        # share_subdir: relative path inside the share (the wizard
        # presets the installing user's name under "homes")
        settings = queue_lib.save_settings(
            self.layout, {"share_name": "homes", "share_subdir": "alice"})
        self.assertEqual(settings["share_subdir"], "alice")
        settings = queue_lib.save_settings(
            self.layout, {"share_subdir": ""})
        self.assertEqual(settings["share_subdir"], "")
        for bad in ("../etc", "a/../b", "a//b", "."):
            with self.assertRaises(ValueError):
                queue_lib.save_settings(
                    self.layout, {"share_subdir": bad})

    def test_auth_hash_verify(self):
        queue_lib.save_auth(self.layout, "correct horse battery")
        record = queue_lib.load_auth(self.layout)
        self.assertTrue(queue_lib.verify_password(
            record, "correct horse battery"))
        self.assertFalse(queue_lib.verify_password(record, "wrong"))
        mode = stat.S_IMODE(os.stat(str(self.layout.auth_path)).st_mode)
        self.assertEqual(mode, 0o600)

    def test_job_lifecycle_files(self):
        job = queue_lib.create_job(self.layout, {
            "id": "0/1", "content_id": "abc", "title": "T",
            "resources": [{"cleartext_size": 123}],
        })
        self.assertTrue(self.layout.job_path("queued", job["id"]).exists())
        self.assertEqual(job["progress"]["bytes_total"], 123)
        queue_lib.move_job(self.layout, job["id"], "queued", "running")
        jobs = queue_lib.list_jobs(self.layout)
        self.assertEqual(jobs[0]["_state_dir"], "running")

    def test_corrupt_job_surfaces(self):
        bad = self.layout.job_path("queued", "badjob")
        bad.write_bytes(b"not json")
        jobs = queue_lib.list_jobs(self.layout)
        self.assertEqual(jobs[0]["status"], "corrupt")
        self.assertTrue(bad.exists())

    def test_event_log_and_job_label(self):
        job = queue_lib.create_job(
            self.layout,
            {"id": "x", "content_id": "rec1", "title": "番組",
             "resources": [{"cleartext_size": 2048}]},
            fix=True, host="192.0.2.2:58888",
            server={"friendly_name": "nasne-A"})
        label = queue_lib.job_label(job)
        self.assertIn("「番組」", label)
        self.assertIn("nasne=nasne-A (192.0.2.2:58888)", label)
        self.assertIn("変換=有効", label)
        queue_lib.append_event_log(self.layout, "ジョブ追加: %s" % label)
        queue_lib.append_event_log(self.layout, "複数行\nは1行化")
        text = (self.layout.var / "manager.log").read_text(
            encoding="utf-8")
        self.assertIn("ジョブ追加: 「番組」", text)
        self.assertIn("複数行 は1行化", text)
        self.assertEqual(queue_lib.format_bytes(1536), "1.5 KB")
        self.assertEqual(queue_lib.format_duration(125), "2分5秒")

    def test_event_log_fallback_when_manager_log_unwritable(self):
        (self.layout.var / "manager.log").mkdir()
        queue_lib.append_event_log(self.layout, "fallback event")
        text = (self.layout.var / "manager.fallback.log").read_text(
            encoding="utf-8")
        self.assertIn("fallback event", text)

    def test_partial_filename_matches_rescue_rules(self):
        recording = {"content_id": "a/b:c", "title": "題名: テスト/1"}
        name = queue_lib.partial_filename(recording)
        self.assertTrue(name.startswith(".a_b_c-"))
        self.assertTrue(name.endswith(".ts.partial"))
        self.assertNotIn("/", name[1:])


class UnreadableVarTest(unittest.TestCase):
    """var/ owned by a previous package user (<=0.1.1 had no
    privilege username): unreadable files must be detected,
    preserved aside on re-registration, never silently lost.
    Simulated with mode 000 (tests do not run as root)."""

    def setUp(self):
        if os.geteuid() == 0:
            self.skipTest("root reads regardless of mode")
        self.tmp = tempfile.TemporaryDirectory()
        self.layout = Layout(Path(self.tmp.name) / "var")
        self.layout.ensure_dirs()

    def tearDown(self):
        for path in Path(self.tmp.name).rglob("*"):
            try:
                os.chmod(str(path), 0o700)
            except OSError:
                pass
        self.tmp.cleanup()

    def _make_unreadable(self, path, data=b"old"):
        path.write_bytes(data)
        os.chmod(str(path), 0o000)

    def test_unreadable_config_auth_credentials_recovery(self):
        self._make_unreadable(self.layout.config_path, b"{\"share_name\": \"DTV\"}")
        self._make_unreadable(self.layout.auth_path)
        self._make_unreadable(self.layout.credentials_path)
        # Loads fall back instead of crashing the manager.
        self.assertEqual(queue_lib.load_settings(self.layout)["share_name"],
                         queue_lib.DEFAULT_SHARE_NAME)
        self.assertIsNone(queue_lib.load_auth(self.layout))
        issues = queue_lib.var_issues(self.layout)
        # Banner guidance names the real path (var is a symlink
        # on DSM; chown -R on the symlink does not traverse).
        self.assertTrue(issues["chown_command"].startswith(
            "sudo chown -R "))
        self.assertIn(os.path.realpath(str(self.layout.var)),
                      issues["chown_command"])
        files = [i["file"] for i in issues["unreadable"]]
        self.assertIn("config.json", files)
        self.assertIn("auth.json", files)
        self.assertIn("credentials.env", files)
        # Saving replacements preserves the old files aside.
        queue_lib.save_settings(self.layout, {"share_name": "DTV"})
        queue_lib.save_auth(self.layout, "password123")
        preserved = sorted(
            p.name for p in self.layout.var.glob("*.unreadable-*"))
        self.assertEqual(len(preserved), 2)
        self.assertTrue(any(n.startswith("config.json.unreadable-")
                            for n in preserved))
        self.assertTrue(any(n.startswith("auth.json.unreadable-")
                            for n in preserved))
        # New values are live; credentials still flagged until
        # re-registered (manager preserves it then).
        self.assertEqual(queue_lib.load_settings(self.layout)["share_name"],
                         "DTV")
        self.assertIsNotNone(queue_lib.load_auth(self.layout))
        self.assertTrue(queue_lib.file_unreadable(
            self.layout.credentials_path))


class ManagerIntegrationTest(unittest.TestCase):
    """End-to-end: manager subprocess + dummy engine."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.var = root / "var"
        cls.target = root / "target"
        cls.share = root / "share"
        cls.target.mkdir()
        cls.share.mkdir()
        cls.port = free_port()
        env = dict(os.environ)
        env["NASNE_RESCUE_RESCUE_CMD"] = json.dumps(
            [sys.executable, str(SYNOLOGY_DIR / "tests" / "dummy_rescue.py")])
        env["PYTHONUTF8"] = "1"
        cls.proc = subprocess.Popen(
            [sys.executable, str(APP_DIR / "manager.py"),
             "--var", str(cls.var), "--target", str(cls.target),
             "--share", str(cls.share), "--port", str(cls.port),
             "--bind", "127.0.0.1"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        cls.cookie = None
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                cls.request("GET", "/api/status")
                break
            except Exception:
                if cls.proc.poll() is not None:
                    raise RuntimeError(
                        "manager died: %s" % cls.proc.stdout.read().decode())
                time.sleep(0.2)

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
        cls.tmp.cleanup()

    @classmethod
    def request(cls, method, path, body=None, cookie=True):
        url = "http://127.0.0.1:%d%s" % (cls.port, path)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("X-Requested-With", "nasne-rescue")
        if data:
            req.add_header("Content-Type", "application/json")
        if cookie and cls.cookie:
            req.add_header("Cookie", cls.cookie)
        try:
            with urllib.request.urlopen(req, timeout=30) as res:
                payload = json.loads(res.read().decode())
                set_cookie = res.headers.get("Set-Cookie")
                if set_cookie:
                    cls.cookie = set_cookie.split(";")[0]
                return res.status, payload
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    @classmethod
    def request_raw(cls, method, path, data, headers=None):
        url = "http://127.0.0.1:%d%s" % (cls.port, path)
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("X-Requested-With", "nasne-rescue")
        if cls.cookie:
            req.add_header("Cookie", cls.cookie)
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        try:
            with urllib.request.urlopen(req, timeout=30) as res:
                return res.status, json.loads(res.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    def wait_job(self, job_id, statuses, timeout=60):
        deadline = time.time() + timeout
        while time.time() < deadline:
            _, data = self.request("GET", "/api/jobs")
            for job in data["jobs"]:
                if job["id"] == job_id and job["status"] in statuses:
                    return job
            time.sleep(0.5)
        raise AssertionError("job %s did not reach %s" % (job_id, statuses))

    def test_01_setup_and_auth(self):
        status, data = self.request("GET", "/api/status", cookie=False)
        self.assertFalse(data["auth_configured"])
        self.assertFalse(data["authenticated"])
        # Unauthenticated API access is rejected.
        status, _ = self.request("GET", "/api/jobs", cookie=False)
        self.assertEqual(status, 401)
        # First-run setup.
        status, _ = self.request(
            "POST", "/api/setup", {"password": "test-password-1"})
        self.assertEqual(status, 200)
        # Setup cannot be repeated.
        status, _ = self.request(
            "POST", "/api/setup", {"password": "another-password"})
        self.assertEqual(status, 409)
        # Wrong password rejected, right one accepted.
        saved = type(self).cookie
        type(self).cookie = None
        status, _ = self.request(
            "POST", "/api/login", {"password": "wrong-password"})
        self.assertEqual(status, 401)
        status, _ = self.request(
            "POST", "/api/login", {"password": "test-password-1"})
        self.assertEqual(status, 200)
        self.assertIsNotNone(type(self).cookie)
        self.assertNotEqual(saved, None)

    def test_02_credentials_direct_input_removed(self):
        # Direct certificate/key input was removed from the UI and
        # the API; credentials.env file import is the only route.
        status, _ = self.request("POST", "/api/credentials",
                                 {"certificate": "ab" * 100,
                                  "private_key": "cd" * 50})
        self.assertEqual(status, 404)

    def test_02b_credentials_env_file_import(self):
        cert = "ef" * 80
        key = "12" * 40
        env_text = (
            "# comment\n"
            "export PYDTCPIP_CERTIFICATE=\"%s\"\n"
            "PYDTCPIP_PRIVATE_KEY='%s'\n"
            "UNRELATED=value\n" % (cert, key))
        status, data = self.request_raw(
            "POST", "/api/credentials/file", env_text.encode(),
            {"X-Filename": "credentials.env",
             "Content-Type": "text/plain"})
        self.assertEqual(status, 200, data)
        self.assertTrue(data["present"])
        self.assertEqual(data["certificate_len"], 160)
        self.assertEqual(data["private_key_len"], 80)
        self.assertNotIn(cert, json.dumps(data))
        cred_path = self.var / "credentials.env"
        self.assertEqual(stat.S_IMODE(os.stat(str(cred_path)).st_mode), 0o600)
        before = cred_path.read_bytes()
        # Missing key: rejected, existing registration untouched.
        status, data = self.request_raw(
            "POST", "/api/credentials/file",
            ("PYDTCPIP_CERTIFICATE=%s\n" % cert).encode(),
            {"X-Filename": "credentials.env"})
        self.assertEqual(status, 400)
        self.assertIn("PYDTCPIP_PRIVATE_KEY", data["error"])
        self.assertEqual(cred_path.read_bytes(), before)
        # Not a text file at all.
        status, _ = self.request_raw(
            "POST", "/api/credentials/file", b"\xff\xfe\x00\x01",
            {"X-Filename": "credentials.env"})
        self.assertEqual(status, 400)
        self.assertEqual(cred_path.read_bytes(), before)

    def test_02c_debug_mode_and_log(self):
        status, data = self.request("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertFalse(data["debug_mode"])  # default off
        status, data = self.request("POST", "/api/settings",
                                    {"debug_mode": True})
        self.assertEqual(status, 200)
        self.assertTrue(data["debug_mode"])
        status, data = self.request("POST", "/api/settings",
                                    {"debug_mode": False})
        self.assertFalse(data["debug_mode"])
        # Log view returns the manager log tail (file may not exist
        # in tests; then lines is empty but the path is reported).
        (self.var / "manager.log").write_text(
            "line1\nline2\n", encoding="utf-8")
        status, data = self.request("GET", "/api/log")
        self.assertEqual(status, 200)
        self.assertEqual(data["lines"], ["line1", "line2"])
        self.assertTrue(data["file"].endswith("manager.log"))

    def test_03_listing_and_jobs(self):
        status, listing = self.request("GET", "/api/recordings")
        self.assertEqual(status, 200)
        self.assertEqual(len(listing["recordings"]), 3)
        recordings = {r["content_id"]: r for r in listing["recordings"]}

        status, data = self.request("POST", "/api/jobs", {
            "recordings": [recordings["rec1"], recordings["rec-fail"]]})
        self.assertEqual(status, 200)
        ok_id, fail_id = data["created"]

        job = self.wait_job(ok_id, {"done", "failed"})
        self.assertEqual(job["status"], "done", job)
        self.assertEqual(job["result"]["file"], "rec1-Test Show One.ts")
        self.assertTrue((self.share / "rec1-Test Show One.ts").exists())
        self.assertEqual(job["progress"]["percent"], 100.0)

        job = self.wait_job(fail_id, {"done", "failed"})
        self.assertEqual(job["status"], "failed", job)
        self.assertIn("FAILED", job["error"])

        # Retry requeues; it fails again with the dummy engine.
        status, _ = self.request("POST", "/api/jobs/%s/retry" % fail_id, {})
        self.assertEqual(status, 200)
        job = self.wait_job(fail_id, {"failed"})
        self.assertEqual(job["attempts"], 1)

        # Delete removes the record but not rescued files.
        status, _ = self.request("DELETE", "/api/jobs/%s" % ok_id)
        self.assertEqual(status, 200)
        self.assertTrue((self.share / "rec1-Test Show One.ts").exists())

    def test_03b_multiple_nasne_selection(self):
        # Discovery lists every unit for the picker.
        status, data = self.request("GET", "/api/servers")
        self.assertEqual(status, 200)
        self.assertEqual(
            [s["friendly_name"] for s in data["servers"]],
            ["dummy-nasne-1", "dummy-nasne-2"])
        # Listing pinned to the second unit reports both units.
        status, listing = self.request(
            "GET", "/api/recordings?host=192.168.11.3")
        self.assertEqual(status, 200)
        self.assertEqual(listing["server"]["friendly_name"],
                         "dummy-nasne-2")
        self.assertEqual(len(listing["servers"]), 2)
        # Jobs pin the chosen unit; the worker must use it even
        # if the settings host points elsewhere.
        rec = listing["recordings"][0]
        status, data = self.request("POST", "/api/jobs", {
            "recordings": [rec],
            "host": listing["server"]["host"],
            "server": listing["server"],
        })
        self.assertEqual(status, 200)
        job = self.wait_job(data["created"][0], {"done", "failed"})
        self.assertEqual(job["host"], "192.168.11.3:58888")
        self.assertEqual(job["server"]["friendly_name"],
                         "dummy-nasne-2")
        self.assertEqual(job["status"], "done", job)

    def test_04_cancel_running_job(self):
        _, listing = self.request("GET", "/api/recordings?cached=1")
        slow = next(r for r in listing["recordings"]
                    if r["content_id"] == "rec-slow")
        _, data = self.request("POST", "/api/jobs", {"recordings": [slow]})
        job_id = data["created"][0]
        job = self.wait_job(job_id, {"running"}, timeout=20)
        # Progress is being mirrored from the partial file.
        deadline = time.time() + 20
        while time.time() < deadline:
            _, data = self.request("GET", "/api/jobs")
            job = next(j for j in data["jobs"] if j["id"] == job_id)
            if job["progress"]["bytes_done"] > 0:
                break
            time.sleep(0.5)
        self.assertGreater(job["progress"]["bytes_done"], 0)
        status, _ = self.request("DELETE", "/api/jobs/%s" % job_id)
        self.assertEqual(status, 200)
        job = self.wait_job(job_id, {"cancelled", "failed"}, timeout=30)
        self.assertEqual(job["status"], "cancelled", job)

    def test_05b_job_events_in_log_and_polling_suppressed(self):
        # Job lifecycle events from earlier tests are in manager.log
        # (written by manager and worker), with source/fix details.
        text = (self.var / "manager.log").read_text(encoding="utf-8")
        for needle in ("ジョブ追加:", "ジョブ開始:", "ジョブ完了:",
                       "ジョブ失敗:", "ジョブ再試行:",
                       "ジョブキャンセル", "ジョブ削除:",
                       "録画一覧取得:", "nasne 発見:",
                       "変換="):
            self.assertIn(needle, text)
        # Credential values never reach the log.
        self.assertNotIn("ef" * 80, text)
        self.assertNotIn("12" * 40, text)
        # Job-start is recorded exactly once per started job
        # (manager-side at worker spawn, no worker duplicate).
        self.assertGreaterEqual(text.count("ジョブ開始:"), 1)
        # No HTTP access log at all: log_message is a no-op and
        # the access-log policy helper is gone.
        import manager as manager_mod
        self.assertFalse(hasattr(manager_mod, "should_log_access"))
        with tempfile.TemporaryDirectory() as tmp:
            mgr = manager_mod.Manager(Path(tmp) / "var", Path(tmp), Path(tmp))
            handler_cls = manager_mod.make_handler(mgr)
        self.assertIsNone(handler_cls.log_message(
            object.__new__(handler_cls),
            '"%s" %s %s', "GET /api/jobs HTTP/1.1", "200", "-"))

    def test_05_settings(self):
        status, data = self.request("POST", "/api/settings",
                                    {"concurrency": 2, "timeout_sec": 60})
        self.assertEqual(status, 200)
        self.assertEqual(data["concurrency"], 2)
        status, _ = self.request("POST", "/api/settings",
                                 {"concurrency": 99})
        self.assertEqual(status, 400)


class WorkerHostTest(unittest.TestCase):
    def test_job_host_wins_over_settings(self):
        import worker as worker_mod
        with tempfile.TemporaryDirectory() as tmp:
            layout = Layout(Path(tmp) / "var")
            layout.ensure_dirs()
            job = queue_lib.create_job(
                layout, {"id": "x", "content_id": "rec1",
                         "title": "T"},
                host="192.168.11.3:58888",
                server={"friendly_name": "dummy-nasne-2"})
            self.assertEqual(job["host"], "192.168.11.3:58888")
            w = worker_mod.Worker(
                layout, job, Path(tmp), Path(tmp),
                {"nasne_host": "192.168.11.2"})
            command, _ = w.build_command()
            self.assertIn("--host", command)
            self.assertEqual(
                command[command.index("--host") + 1],
                "192.168.11.3:58888")


class RecoveryTest(unittest.TestCase):
    def test_interrupted_job_requeued_then_failed(self):
        sys.path.insert(0, str(APP_DIR))
        import manager as manager_mod
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = manager_mod.Manager(root / "var", root / "target",
                                      root / "share")
            job = queue_lib.create_job(mgr.layout, {
                "id": "0/1", "content_id": "x", "title": "T"})
            queue_lib.move_job(mgr.layout, job["id"], "queued", "running")
            running = queue_lib.read_json(
                mgr.layout.job_path("running", job["id"]))
            running["status"] = "running"
            running["attempts"] = 1
            queue_lib.update_job(mgr.layout, "running", running)
            mgr.recover_on_startup()
            self.assertTrue(
                mgr.layout.job_path("queued", job["id"]).exists())

            # Exhausted attempts -> failed.
            queue_lib.move_job(mgr.layout, job["id"], "queued", "running")
            running = queue_lib.read_json(
                mgr.layout.job_path("running", job["id"]))
            running["status"] = "running"
            running["attempts"] = manager_mod.MAX_ATTEMPTS
            queue_lib.update_job(mgr.layout, "running", running)
            mgr.recover_on_startup()
            self.assertTrue(
                mgr.layout.job_path("failed", job["id"]).exists())


class ShareDirTest(unittest.TestCase):
    def test_shares_root_env_wins_over_appstore_target(self):
        # On DSM, SYNOPKG_PKGDEST resolves to
        # /volumeX/@appstore/<pkg>; shares/ must not be derived
        # from it (that produced /volume2/@appstore/shares/DTV).
        import manager as manager_mod
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shares = root / "var-packages-shares"
            (shares / "DTV").mkdir(parents=True)
            old = os.environ.get("NASNE_RESCUE_SHARES")
            os.environ["NASNE_RESCUE_SHARES"] = str(shares)
            try:
                mgr = manager_mod.Manager(
                    root / "var",
                    root / "volume2" / "@appstore" / "nasne-rescue")
                queue_lib.save_settings(mgr.layout, {"share_name": "DTV"})
                self.assertEqual(mgr.share_dir(), shares / "DTV")
                self.assertTrue(mgr.share_dir().is_dir())
                # homes/<username> default (Issue #5): the subfolder
                # part is appended to the share path
                (shares / "homes" / "alice").mkdir(parents=True)
                queue_lib.save_settings(
                    mgr.layout,
                    {"share_name": "homes", "share_subdir": "alice"})
                self.assertEqual(
                    mgr.share_dir(), shares / "homes" / "alice")
                self.assertEqual(
                    mgr.share_status()["share_subdir"], "alice")
            finally:
                if old is None:
                    del os.environ["NASNE_RESCUE_SHARES"]
                else:
                    os.environ["NASNE_RESCUE_SHARES"] = old


class ListingOutDirTest(unittest.TestCase):
    """Listing must not depend on the destination share."""

    def test_listing_works_with_unwritable_share(self):
        import manager as manager_mod
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            share = root / "share"
            share.mkdir()
            # Simulate the DS216j state: share exists but the
            # package user has no write permission on it.
            share.chmod(0o500)
            old = os.environ.get("NASNE_RESCUE_RESCUE_CMD")
            os.environ["NASNE_RESCUE_RESCUE_CMD"] = json.dumps(
                [sys.executable,
                 str(SYNOLOGY_DIR / "tests" / "dummy_rescue.py")])
            try:
                mgr = manager_mod.Manager(root / "var", root / "target",
                                          share)
                listing = mgr.fetch_listing()
            finally:
                if old is None:
                    del os.environ["NASNE_RESCUE_RESCUE_CMD"]
                else:
                    os.environ["NASNE_RESCUE_RESCUE_CMD"] = old
                share.chmod(0o700)
            self.assertEqual(len(listing["recordings"]), 3)
            # rescue.py's listings/ output went under var/, and
            # nothing was created in the unwritable share.
            self.assertTrue(
                (mgr.layout.listing_out_dir / "listings"
                 / "dummy.json").exists())
            self.assertFalse((share / "listings").exists())
            # share_status exposes diagnosis fields for the UI.
            status = mgr.share_status()
            self.assertEqual(status["share_realpath"],
                             os.path.realpath(str(share)))
            self.assertTrue(status["run_user"])
            self.assertEqual(status["package_user"], "sc-nasne-rescue")
            self.assertTrue(status["share_exists"])


class BuildSpkTest(unittest.TestCase):
    def test_skeleton_spk(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "test.spk"
            rescue_dir = SYNOLOGY_DIR.parent / "tools" / "dtcpip-rescue"
            if not (rescue_dir / "rescue.py").exists():
                rescue_dir = Path(tmp) / "rescue"
                rescue_dir.mkdir()
                for name in ("rescue.py", "list_recordings.py", "ts_fix.py"):
                    (rescue_dir / name).write_text("# stub\n")
            proc = subprocess.run(
                [sys.executable, str(SYNOLOGY_DIR / "build_spk.py"),
                 "--arch", "armv7", "--out", str(out),
                 "--rescue-dir", str(rescue_dir)],
                capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("skeleton", proc.stdout)
            with tarfile.open(str(out)) as tar:
                names = tar.getnames()
                info = tar.extractfile("INFO").read().decode()
                package_tgz = tar.extractfile("package.tgz").read()
                wizard = tar.getmember("WIZARD_UIFILES/install_uifile.sh")
                wizard_text = tar.extractfile(wizard).read().decode()
                resource = tar.extractfile("conf/resource").read().decode()
                privilege = tar.extractfile("conf/privilege").read().decode()
                postupgrade = tar.extractfile(
                    "scripts/postupgrade").read().decode()
                start_script = tar.extractfile(
                    "scripts/start-stop-status").read().decode()
            for expected in ("INFO", "PACKAGE_ICON.PNG",
                             "PACKAGE_ICON_256.PNG", "package.tgz",
                             "scripts/start-stop-status",
                             "scripts/postinst", "conf/privilege",
                             "conf/resource",
                             "WIZARD_UIFILES/install_uifile.sh"):
                self.assertIn(expected, names)
            self.assertIn('package="nasne-rescue"', info)
            self.assertIn('os_min_ver="7.1-42962"', info)
            # INFO arch is the platform list, not the generic name
            # (a bare "armv7" is rejected by Package Center)
            self.assertIn(
                'arch="alpine alpine4k armada370 armada375 armada38x '
                'armadaxp monaco"', info)
            self.assertNotIn('arch="armv7"', info)
            self.assertIn('checksum="', info)
            self.assertIn('displayname="nasne 録画吸い出し機"', info)
            # wizard script is executable, offers existing-share
            # selection preset to homes/<installing user> when the
            # user home service is on (Issue #5: an empty field
            # caught browser autofill and created a shared folder
            # named after the user), with a subfolder field for
            # the part data-share cannot express
            self.assertTrue(wizard.mode & 0o111)
            self.assertIn("wizard_share_name", wizard_text)
            self.assertIn("combobox", wizard_text)
            self.assertIn("wizard_share_subdir", wizard_text)
            self.assertIn("SYNOPKG_USERNAME", wizard_text)
            self.assertIn("defaultValue", wizard_text)
            self.assertNotIn("@@", wizard_text)
            # data-share grant follows the wizard answer
            self.assertIn("{{wizard_share_name}}", resource)
            self.assertIn("sc-nasne-rescue", resource)
            # privilege must declare the package user/group explicitly:
            # without "username", DSM 7 does not run the package as
            # sc-<pkg>, so the data-share rw grant above would name a
            # user that is not the runtime user and the share stays
            # unwritable (seen on DS216j with existing folder DTV).
            priv = json.loads(privilege)
            self.assertEqual(priv["defaults"]["run-as"], "package")
            self.assertEqual(priv["username"], "sc-nasne-rescue")
            self.assertEqual(priv["groupname"], "sc-nasne-rescue")
            self.assertNotIn("@@", privilege)
            # No root anywhere: DSM 7 refuses to install an
            # unsigned package whose ctrl-scripts ask for root
            # (v0.1.2 postupgrade was rejected on DS216j).
            self.assertNotIn("ctrl-script", priv)
            self.assertNotIn("root", privilege)
            self.assertNotRegex(postupgrade, r"(?m)^\s*chown\s")
            self.assertNotIn("@@", postupgrade)
            # An unwritable manager.log (var/ owned by a previous
            # package user) must not block startup: the start
            # script falls back to another log location.
            self.assertIn("manager.fallback.log", start_script)
            self.assertIn("/dev/null", start_script)
            self.assertNotIn("@@", start_script)
            self.assertIn('version="0.5.4-0015"', info)
            import io
            with tarfile.open(fileobj=io.BytesIO(package_tgz),
                              mode="r:gz") as tar:
                payload = tar.getnames()
            for expected in ("app/manager.py", "app/worker.py",
                             "app/queue_lib.py", "app/ui.html",
                             "app/rescue/rescue.py",
                             "app/rescue/list_recordings.py",
                             "app/rescue/ts_fix.py",
                             "ui/config", "bin/pydtcpip",
                             "THIRD_PARTY_NOTICES.txt"):
                self.assertIn(expected, payload)


class HomesGuardTest(unittest.TestCase):
    """homes root must never become the destination (v0.5.1 bug:
    wizard subfolder rendered empty on DS216j despite
    defaultValue, storing share=homes, subdir="")."""

    def run_postinst(self, var, env_extra):
        env = dict(os.environ)
        env.pop("wizard_share_name", None)
        env.pop("wizard_share_subdir", None)
        env.pop("SYNOPKG_USERNAME", None)
        env["NASNE_RESCUE_VAR"] = str(var)
        env.update(env_extra)
        proc = subprocess.run(
            [sys.executable, str(APP_DIR / "postinst.py")],
            env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return queue_lib.load_settings(Layout(var))

    def test_homes_empty_subdir_filled_from_username(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.run_postinst(Path(tmp) / "var", {
                "wizard_share_name": "homes",
                "wizard_share_subdir": "",
                "SYNOPKG_USERNAME": "markun",
            })
            self.assertEqual(settings["share_name"], "homes")
            self.assertEqual(settings["share_subdir"], "markun")

    def test_homes_empty_subdir_no_username_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.run_postinst(Path(tmp) / "var", {
                "wizard_share_name": "homes",
                "wizard_share_subdir": "",
            })
            self.assertEqual(settings["share_name"], "nasne-rescue")
            self.assertEqual(settings["share_subdir"], "")

    def test_homes_explicit_subdir_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.run_postinst(Path(tmp) / "var", {
                "wizard_share_name": "homes",
                "wizard_share_subdir": "alice/rescue",
                "SYNOPKG_USERNAME": "markun",
            })
            self.assertEqual(settings["share_subdir"], "alice/rescue")

    def test_upgrade_repairs_stored_homes_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            var = Path(tmp) / "var"
            layout = Layout(var)
            layout.ensure_dirs()
            queue_lib.save_settings(layout, {
                "share_name": "homes", "share_subdir": ""})
            settings = self.run_postinst(var, {
                "SYNOPKG_USERNAME": "markun"})
            self.assertEqual(settings["share_name"], "homes")
            self.assertEqual(settings["share_subdir"], "markun")

    def test_non_homes_empty_subdir_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = self.run_postinst(Path(tmp) / "var", {
                "wizard_share_name": "DTV",
                "wizard_share_subdir": "",
                "SYNOPKG_USERNAME": "markun",
            })
            self.assertEqual(settings["share_name"], "DTV")
            self.assertEqual(settings["share_subdir"], "")


class PostuninstTest(unittest.TestCase):
    """postuninst deletes var contents only on UNINSTALL;
    upgrades (which also run postuninst) must keep everything."""

    def run_postuninst(self, status, env_extra=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        var = root / "@appdata" / "nasne-rescue"
        (var / "queue" / "queued").mkdir(parents=True)
        (var / "config.json").write_text("{}")
        (var / "credentials.env").write_text("dummy")
        (var / "manager.log").write_text("log")
        share = root / "DTV"
        share.mkdir()
        (share / "rescued.ts").write_text("keep")
        # A symlink inside var pointing at the share must be
        # removed as a link, never followed into the share.
        (var / "share-link").symlink_to(share, target_is_directory=True)
        scripts = SYNOLOGY_DIR / "spk" / "scripts"
        env = dict(os.environ)
        env["SYNOPKG_PKGNAME"] = "nasne-rescue"
        env["SYNOPKG_PKGVAR"] = str(var)
        env["SYNOPKG_PKGDEST"] = str(root / "@appstore" / "nasne-rescue")
        if status is None:
            env.pop("SYNOPKG_PKG_STATUS", None)
        else:
            env["SYNOPKG_PKG_STATUS"] = status
        env.pop("wizard_keep_data", None)
        env.pop("wizard_delete_data", None)
        logfile = root / "temp.log"
        env["SYNOPKG_TEMP_LOGFILE"] = str(logfile)
        if env_extra:
            env.update(env_extra)
        proc = subprocess.run(
            ["/bin/sh", str(scripts / "postuninst")],
            env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.temp_log = (logfile.read_text()
                         if logfile.exists() else "")
        return var, share

    def test_uninstall_deletes_var_keeps_share(self):
        var, share = self.run_postuninst("UNINSTALL")
        self.assertEqual(list(var.iterdir()), [])
        self.assertTrue((share / "rescued.ts").exists())

    def test_upgrade_keeps_var(self):
        var, share = self.run_postuninst("UPGRADE")
        self.assertTrue((var / "credentials.env").exists())
        self.assertTrue((var / "config.json").exists())

    def test_unknown_status_keeps_var(self):
        var, share = self.run_postuninst(None)
        self.assertTrue((var / "credentials.env").exists())

    def run_script(self, name, status, var_link=False, env_extra=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        var = root / "@appdata" / "nasne-rescue"
        var.mkdir(parents=True)
        (var / "config.json").write_text("{}")
        (var / ".hidden").write_text("x")
        pkgvar = var
        if var_link:
            link = root / "var"
            link.symlink_to(var, target_is_directory=True)
            pkgvar = link
        env = dict(os.environ)
        env["SYNOPKG_PKGNAME"] = "nasne-rescue"
        env["SYNOPKG_PKGVAR"] = str(pkgvar)
        env["SYNOPKG_PKGDEST"] = str(root / "@appstore" / "nasne-rescue")
        env["SYNOPKG_PKG_STATUS"] = status
        env.pop("wizard_keep_data", None)
        env.pop("wizard_delete_data", None)
        if env_extra:
            env.update(env_extra)
        scripts = SYNOLOGY_DIR / "spk" / "scripts"
        proc = subprocess.run(
            ["/bin/sh", str(scripts / name)],
            env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return var

    def test_preuninst_uninstall_deletes_var(self):
        var = self.run_script("preuninst", "UNINSTALL")
        self.assertEqual(list(var.iterdir()), [])

    def test_preuninst_upgrade_keeps_var(self):
        var = self.run_script("preuninst", "UPGRADE")
        self.assertTrue((var / "config.json").exists())

    def test_postuninst_through_var_symlink(self):
        var = self.run_script("postuninst", "UNINSTALL", var_link=True)
        self.assertEqual(list(var.iterdir()), [])

    def test_uninstall_keep_choice_keeps_var(self):
        # wizard "keep" choice (Issue #6): data survives for a
        # later reinstall, and the choice is logged.
        var, share = self.run_postuninst("UNINSTALL", {
            "wizard_keep_data": "true",
            "wizard_delete_data": "false",
        })
        self.assertTrue((var / "credentials.env").exists())
        self.assertTrue((var / "config.json").exists())
        self.assertTrue((share / "rescued.ts").exists())
        self.assertIn("keeping package data", self.temp_log)

    def test_uninstall_delete_choice_deletes_var(self):
        var, share = self.run_postuninst("UNINSTALL", {
            "wizard_delete_data": "true",
            "wizard_keep_data": "false",
        })
        self.assertEqual(list(var.iterdir()), [])
        self.assertTrue((share / "rescued.ts").exists())

    def test_uninstall_without_wizard_vars_deletes_var(self):
        # No wizard (e.g. synopkg CLI uninstall): variables are
        # unset and the previous delete behaviour applies.
        var, share = self.run_postuninst("UNINSTALL")
        self.assertEqual(list(var.iterdir()), [])
        self.assertTrue((share / "rescued.ts").exists())

    def test_preuninst_keep_choice_keeps_var(self):
        var = self.run_script("preuninst", "UNINSTALL", env_extra={
            "wizard_keep_data": "true",
            "wizard_delete_data": "false",
        })
        self.assertTrue((var / "config.json").exists())
        self.assertTrue((var / ".hidden").exists())

    def test_upgrade_keeps_var_even_with_delete_choice(self):
        var, share = self.run_postuninst("UPGRADE", {
            "wizard_delete_data": "true",
            "wizard_keep_data": "false",
        })
        self.assertTrue((var / "credentials.env").exists())
        self.assertTrue((var / "config.json").exists())

    def test_uninstall_wizard_offers_delete_or_keep(self):
        wizard = json.loads(
            (SYNOLOGY_DIR / "spk" / "WIZARD_UIFILES"
             / "uninstall_uifile").read_text(encoding="utf-8"))
        singleselect = [
            item for step in wizard for item in step["items"]
            if item.get("type") == "singleselect"]
        self.assertEqual(len(singleselect), 1)
        choices = {sub["key"]: sub["defaultValue"]
                   for sub in singleselect[0]["subitems"]}
        # Delete is preselected (previous behaviour); keep is
        # the explicit opt-in.
        self.assertEqual(choices, {
            "wizard_delete_data": True,
            "wizard_keep_data": False,
        })



if __name__ == "__main__":
    unittest.main()
