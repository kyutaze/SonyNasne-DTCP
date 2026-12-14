#!/usr/bin/env python3
"""Dummy rescue engine for tests: mimics rescue.py list/fetch surface.

- list: prints a JSON listing with three recordings.
- fetch --id <id>: writes .<file>.partial gradually, then renames to
  the final name and prints an OK line.  IDs containing "fail" exit 1;
  IDs containing "slow" take ~30 s (for cancel tests).
"""

import json
import os
import sys
import time
from pathlib import Path

RECORDINGS = [
    {"id": "0/video/all/1", "content_id": "rec1", "title": "Test Show One",
     "date": "2026-12-01T21:00:00", "channel_name": "TEST-TV",
     "duration": 1800,
     "remaining_copy_count": {"status": "ok", "value": 9},
     "resources": [{"url": "http://example.invalid/1",
                    "protocol_info": "x", "size": 300000,
                    "cleartext_size": 300000, "is_original": True}]},
    {"id": "0/video/all/2", "content_id": "rec-fail", "title": "Failing Show",
     "date": "2026-12-02T21:00:00", "channel_name": "TEST-TV",
     "duration": 1800,
     "remaining_copy_count": {"status": "ok", "value": 9},
     "resources": [{"url": "http://example.invalid/2",
                    "protocol_info": "x", "size": 1000,
                    "cleartext_size": 1000, "is_original": True}]},
    {"id": "0/video/all/3", "content_id": "rec-slow", "title": "Slow Show",
     "date": "2026-12-03T21:00:00", "channel_name": "TEST-TV",
     "duration": 1800,
     "remaining_copy_count": {"status": "ok", "value": 9},
     "resources": [{"url": "http://example.invalid/3",
                    "protocol_info": "x", "size": 3000000,
                    "cleartext_size": 3000000, "is_original": True}]},
]


SERVERS = [
    {"friendly_name": "dummy-nasne-1", "name": "dummy-nasne-1",
     "model_name": "CECH-ZNR2J", "profile": "sie_nasne",
     "location": "http://192.168.11.2:58888/",
     "host": "192.168.11.2:58888"},
    {"friendly_name": "dummy-nasne-2", "name": "dummy-nasne-2",
     "model_name": "CUHJ-15004", "profile": "sie_nasne",
     "location": "http://192.168.11.3:58888/",
     "host": "192.168.11.3:58888"},
]


def filename(recording):
    return "%s-%s.ts" % (recording["content_id"], recording["title"])


def main(argv):
    command = argv[1]
    args = argv[2:]
    opts = {}
    i = 0
    while i < len(args):
        if args[i].startswith("--") and i + 1 < len(args) \
                and not args[i + 1].startswith("--"):
            opts[args[i]] = args[i + 1]
            i += 2
        else:
            opts[args[i]] = True
            i += 1

    if command == "discover":
        print(json.dumps({"servers": SERVERS}))
        return 0

    if command == "list":
        # Real rescue.py saves the listing under <out-dir>/listings/;
        # mimic that so tests catch an --out-dir the manager cannot
        # write to (e.g. the destination share before its ACL grant).
        listings = Path(opts["--out-dir"]) / "listings"
        listings.mkdir(parents=True, exist_ok=True)
        (listings / "dummy.json").write_text("{}")
        host = opts.get("--host") or ""
        server = next(
            (s for s in SERVERS if host and host in s["host"]),
            SERVERS[0])
        print(json.dumps({
            "server": server,
            "servers": SERVERS,
            "recordings": RECORDINGS,
        }))
        return 0

    if command == "fetch":
        recording = next(
            (r for r in RECORDINGS if r["content_id"] == opts["--id"]), None
        )
        if recording is None:
            print("recording ID not found", file=sys.stderr)
            return 2
        out_dir = Path(opts["--out-dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        name = filename(recording)
        final = out_dir / name
        partial = out_dir / ("." + name + ".partial")
        total = recording["resources"][0]["cleartext_size"]
        if "fail" in recording["content_id"]:
            partial.write_bytes(b"x" * 100)
            print("FAILED: %s (exit 1, 100 bytes)" % recording["title"])
            return 1
        if final.exists() and not opts.get("--force"):
            print("skip (already fetched): %s" % name)
            return 0
        chunks = 30 if "slow" in recording["content_id"] else 6
        delay = 1.0 if "slow" in recording["content_id"] else 0.2
        with open(str(partial), "wb") as f:
            for _ in range(chunks):
                f.write(b"\x47" * (total // chunks))
                f.flush()
                print("transferring...", flush=True)
                time.sleep(delay)
        os.replace(str(partial), str(final))
        print("OK: %s (%d bytes, sha256 %s)" % (name, total, "ab" * 32))
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
