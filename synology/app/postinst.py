#!/usr/bin/env python3
"""Post-install/upgrade setup, run by scripts/postinst and postupgrade.

Reads wizard answers from the environment (wizard_share_name,
wizard_nasne_host, wizard_admin_password), creates the var layout,
records non-secret settings into var/config.json (existing settings are
kept), and stores only a hash of the wizard password.  Without a
wizard password, the Web UI offers first-run password setup instead.
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import queue_lib
from queue_lib import Layout


def main():
    var_dir = os.environ.get("NASNE_RESCUE_VAR") or os.environ.get("SYNOPKG_PKGVAR")
    if not var_dir:
        print("var directory unknown", file=sys.stderr)
        return 2
    layout = Layout(var_dir)
    for failed in layout.ensure_dirs():
        print("cannot create %s (owner mismatch?)" % failed,
              file=sys.stderr)

    update = {}
    share_name = (os.environ.get("wizard_share_name") or "").strip()
    if share_name:
        update["share_name"] = share_name
    # Present (possibly empty) only when the install wizard ran;
    # on upgrade the key is absent and the stored value is kept.
    if "wizard_share_subdir" in os.environ:
        update["share_subdir"] = (
            os.environ.get("wizard_share_subdir") or "").strip().strip("/")
    nasne_host = (os.environ.get("wizard_nasne_host") or "").strip()
    if nasne_host:
        update["nasne_host"] = nasne_host
    if update or not layout.config_path.exists():
        try:
            queue_lib.save_settings(layout, update)
        except Exception as exc:
            print("settings not saved: %s" % exc, file=sys.stderr)

    password = os.environ.get("wizard_admin_password") or ""
    if password and queue_lib.load_auth(layout) is None:
        try:
            queue_lib.save_auth(layout, password)
        except Exception as exc:
            print("password not saved: %s" % exc, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
