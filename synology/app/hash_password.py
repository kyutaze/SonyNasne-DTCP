#!/usr/bin/env python3
"""Set the Web UI password hash from an environment variable.

Used by scripts/postinst when the install wizard collected a password:
the value arrives via $wizard_admin_password, is hashed here, and only
the hash is stored (var/auth.json, 0600).  The password itself is never
written to disk or printed.

Usage: NASNE_RESCUE_VAR=<var dir> wizard_admin_password=... hash_password.py
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import queue_lib
from queue_lib import Layout


def main():
    var_dir = os.environ.get("NASNE_RESCUE_VAR")
    password = os.environ.get("wizard_admin_password") or ""
    if not var_dir:
        print("NASNE_RESCUE_VAR is not set", file=sys.stderr)
        return 2
    if not password:
        # No wizard password: first-run setup in the Web UI instead.
        return 0
    layout = Layout(var_dir)
    layout.ensure_dirs()
    if queue_lib.load_auth(layout) is not None:
        # Upgrade/reinstall: keep the existing password.
        return 0
    queue_lib.save_auth(layout, password)
    return 0


if __name__ == "__main__":
    sys.exit(main())
