#!/usr/bin/env python3
"""Rescue worker: runs one queued job as a child process of the manager.

The worker executes tools/dtcpip-rescue/rescue.py (fetch --id ...) as a
subprocess and mirrors progress into the job JSON:

  - bytes_done is polled from the ".partial" file rescue.py writes into
    the output (shared folder) directory,
  - stdout/stderr lines are appended to var/logs/job-<id>.log and the
    last lines are kept in the job JSON as log_tail,
  - on exit the job JSON is finalized and renamed running/ -> done/ or
    failed/.

Credential values are never handled here: only the path of
credentials.env is passed to rescue.py, which passes it on to pydtcpip.

Test hook: if NASNE_RESCUE_RESCUE_CMD is set (JSON list), that command
is executed instead of rescue.py, with the same arguments appended.
The unit tests use it with a dummy engine; it is not set on DSM.
"""

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import queue_lib
from queue_lib import Layout, now_iso, partial_filename, read_json, update_job

LOG_TAIL_LINES = 30
PROGRESS_INTERVAL_SEC = 2.0


class Worker(object):
    def __init__(self, layout, job, target_dir, share_dir, settings):
        self.layout = layout
        self.job = job
        self.target_dir = Path(target_dir)
        self.share_dir = Path(share_dir)
        self.settings = settings
        self.proc = None
        self.cancelled = False
        self.log_tail = list(job.get("log_tail") or [])
        self._lock = threading.Lock()
        self._last_write = 0.0
        self._speed_ema = None
        self._last_bytes = 0
        self._last_bytes_at = None
        self._started_monotonic = None

    # ------------------------------------------------------------ command

    def build_command(self):
        recording = self.job["recording"]
        options = self.job.get("options") or {}
        args = ["fetch", "--id", str(recording["content_id"])]
        if options.get("force"):
            args.append("--force")
        if options.get("fix"):
            args.append("--fix")
        timeout = int(self.settings.get("timeout_sec") or 0)
        if timeout > 0:
            args += ["--timeout", str(timeout)]
        args += [
            "--credentials", str(self.layout.credentials_path),
            "--data-dir", str(self.layout.engine_data_dir),
            "--out-dir", str(self.share_dir),
            "--logs-dir", str(self.layout.logs_dir),
        ]
        host = (self.job.get("host")
                or self.settings.get("nasne_host") or "").strip()
        if host:
            args += ["--host", host]

        override = os.environ.get("NASNE_RESCUE_RESCUE_CMD")
        if override:
            return json.loads(override) + args, self.child_env()

        python = self.bundled_python()
        rescue_py = self.target_dir / "app" / "rescue" / "rescue.py"
        return [str(python), str(rescue_py)] + args, self.child_env()

    def bundled_python(self):
        candidate = self.target_dir / "python" / "bin" / "python3"
        if candidate.exists():
            return candidate
        return Path(sys.executable)

    def child_env(self):
        env = dict(os.environ)
        # Credential values must come from credentials.env only.
        for key in list(env):
            if key.startswith("PYDTCPIP_"):
                del env[key]
        python = self.bundled_python()
        env["PYDTCPIP_PYTHON"] = str(python)
        wrapper = self.target_dir / "bin" / "pydtcpip"
        if wrapper.exists():
            env["PYDTCPIP_BIN"] = str(wrapper)
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        # Bundled shared libraries (libssl, libffi, ...) live in the
        # Python tree; make sure the engine resolves them from there.
        python_lib = self.target_dir / "python" / "lib"
        if python_lib.is_dir():
            existing = env.get("LD_LIBRARY_PATH")
            env["LD_LIBRARY_PATH"] = str(python_lib) + (
                os.pathsep + existing if existing else ""
            )
        return env

    # ------------------------------------------------------------- status

    def write_job(self, force=False):
        now = time.time()
        with self._lock:
            if not force and now - self._last_write < PROGRESS_INTERVAL_SEC:
                return
            self._last_write = now
            self.job["log_tail"] = self.log_tail[-LOG_TAIL_LINES:]
            try:
                update_job(self.layout, "running", self.job)
            except OSError:
                pass

    def append_log(self, line):
        with self._lock:
            self.log_tail.append(line.rstrip("\n"))
            del self.log_tail[:-LOG_TAIL_LINES]

    def poll_progress(self, stop_event):
        partial = self.share_dir / partial_filename(self.job["recording"])
        total = (self.job.get("progress") or {}).get("bytes_total")
        while not stop_event.wait(PROGRESS_INTERVAL_SEC):
            try:
                done = partial.stat().st_size
            except OSError:
                continue
            now = time.time()
            if self._last_bytes_at is not None and now > self._last_bytes_at:
                rate = (done - self._last_bytes) / (now - self._last_bytes_at)
                if rate >= 0:
                    if self._speed_ema is None:
                        self._speed_ema = rate
                    else:
                        self._speed_ema = 0.5 * self._speed_ema + 0.5 * rate
            self._last_bytes = done
            self._last_bytes_at = now
            progress = self.job.setdefault("progress", {})
            progress["bytes_done"] = done
            progress["bytes_total"] = total
            progress["percent"] = (
                round(100.0 * done / total, 1) if total else None
            )
            progress["speed_bps"] = (
                int(self._speed_ema) if self._speed_ema is not None else None
            )
            progress["updated_at"] = now_iso()
            self.write_job()

    # ---------------------------------------------------------------- run

    def run(self):
        self.job["status"] = "running"
        self.job["started_at"] = now_iso()
        self.job["attempts"] = int(self.job.get("attempts") or 0) + 1
        self._started_monotonic = time.monotonic()
        self.write_job(force=True)
        host = (self.job.get("host")
                or self.settings.get("nasne_host") or "").strip()
        queue_lib.append_event_log(
            self.layout,
            "ジョブ開始: %s 試行=%d サイズ=%s%s" % (
                queue_lib.job_label(self.job), self.job["attempts"],
                queue_lib.format_bytes(
                    (self.job.get("progress") or {}).get("bytes_total")),
                "" if self.job.get("host") or not host
                else " nasne=%s (設定)" % host))

        command, env = self.build_command()
        log_path = self.layout.logs_dir / ("job-%s.log" % self.job["id"])
        self.layout.logs_dir.mkdir(parents=True, exist_ok=True)
        self.share_dir.mkdir(parents=True, exist_ok=True)

        def on_sigterm(signum, frame):
            self.cancelled = True
            if self.proc is not None and self.proc.poll() is None:
                try:
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
                except OSError:
                    pass

        signal.signal(signal.SIGTERM, on_sigterm)
        signal.signal(signal.SIGINT, on_sigterm)

        stop_event = threading.Event()
        poller = threading.Thread(
            target=self.poll_progress, args=(stop_event,), daemon=True
        )
        poller.start()

        exit_code = None
        error = None
        try:
            with open(str(log_path), "a", encoding="utf-8") as log:
                log.write("# worker started %s\n" % now_iso())
                log.write("# command: %s\n" % " ".join(command))
                log.flush()
                self.proc = subprocess.Popen(
                    command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    env=env,
                    start_new_session=True,
                )
                for raw in self.proc.stdout:
                    line = raw.decode("utf-8", errors="replace")
                    log.write(line)
                    log.flush()
                    self.append_log(line)
                    self.write_job()
                exit_code = self.proc.wait()
                log.write("# worker exit code: %s\n" % exit_code)
        except Exception as exc:  # spawn failure etc.
            error = "ワーカー起動失敗: %s" % exc
        finally:
            stop_event.set()
            poller.join(timeout=PROGRESS_INTERVAL_SEC + 1)

        return self.finalize(exit_code, error)

    def finalize(self, exit_code, error):
        self.job["finished_at"] = now_iso()
        if self.cancelled:
            self.job["status"] = "cancelled"
            self.job["error"] = "キャンセルされました"
            dest = "failed"
        elif error is not None:
            self.job["status"] = "failed"
            self.job["error"] = error
            dest = "failed"
        elif exit_code == 0:
            self.job["status"] = "done"
            self.job["error"] = None
            self.job["result"] = self.parse_result()
            progress = self.job.setdefault("progress", {})
            if progress.get("bytes_total"):
                progress["bytes_done"] = progress["bytes_total"]
                progress["percent"] = 100.0
            dest = "done"
        else:
            self.job["status"] = "failed"
            tail = [l for l in self.log_tail if l.strip()]
            self.job["error"] = tail[-1] if tail else (
                "rescue.py が終了コード %s で失敗しました" % exit_code
            )
            dest = "failed"
        self.job["log_tail"] = self.log_tail[-LOG_TAIL_LINES:]
        # Finalize content first, then rename: if we die between the two,
        # the manager's startup recovery moves it by status.
        update_job(self.layout, "running", self.job)
        queue_lib.move_job(self.layout, self.job["id"], "running", dest)
        elapsed = (time.monotonic() - self._started_monotonic
                   if self._started_monotonic is not None else None)
        label = queue_lib.job_label(self.job)
        if self.job["status"] == "done":
            result = self.job.get("result") or {}
            size = result.get("bytes") or (
                self.job.get("progress") or {}).get("bytes_total")
            speed = ""
            if size and elapsed and elapsed > 0:
                speed = " 平均=%.1f MB/s" % (size / elapsed / 1048576.0)
            queue_lib.append_event_log(
                self.layout,
                "ジョブ完了: %s サイズ=%s 所要=%s%s ファイル=%s" % (
                    label, queue_lib.format_bytes(size),
                    queue_lib.format_duration(elapsed or 0), speed,
                    result.get("file") or "-"))
        elif self.job["status"] == "cancelled":
            queue_lib.append_event_log(
                self.layout,
                "ジョブキャンセル: %s 所要=%s" % (
                    label, queue_lib.format_duration(elapsed or 0)))
        else:
            queue_lib.append_event_log(
                self.layout,
                "ジョブ失敗: %s 所要=%s 理由=%s" % (
                    label, queue_lib.format_duration(elapsed or 0),
                    self.job.get("error") or "-"))
        return 0 if dest == "done" else 1

    def parse_result(self):
        """Extract file/size/sha256 from rescue.py's OK:/skip lines."""
        for line in reversed(self.log_tail):
            if line.startswith("OK: "):
                # OK: <filename> (<bytes> bytes, sha256 <hex>)
                try:
                    rest = line[4:]
                    filename, _, tail = rest.rpartition(" (")
                    size = int(tail.split(" bytes")[0])
                    sha = tail.split("sha256 ")[1].rstrip(")").strip()
                    return {"file": filename, "bytes": size, "sha256": sha}
                except Exception:
                    return {"message": line}
            if line.startswith("skip (already fetched): "):
                return {
                    "file": line.split(": ", 1)[1],
                    "skipped": True,
                }
        return None


def main(argv=None):
    parser = argparse.ArgumentParser(description="nasne rescue worker (one job)")
    parser.add_argument("--var", required=True)
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--share", required=True)
    args = parser.parse_args(argv)

    layout = Layout(args.var)
    job_path = layout.job_path("running", args.job_id)
    job = read_json(job_path)
    settings = queue_lib.load_settings(layout)
    worker = Worker(layout, job, args.target, args.share, settings)
    return worker.run()


if __name__ == "__main__":
    sys.exit(main())
