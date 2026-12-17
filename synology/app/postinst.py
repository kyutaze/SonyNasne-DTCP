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

    # homes guard: the "homes" shared folder root holds every
    # user's home folder and is never a valid destination by
    # itself; only homes/<user> is.  On DS216j (DSM 7.x) the
    # wizard rendered the subfolder textfield empty even though
    # install_uifile.sh emitted defaultValue=<installing user>
    # (the description text in the same wizard showed
    # homes/<user>, so SYNOPKG_USERNAME detection itself worked),
    # and the empty answer was stored verbatim, pointing the
    # destination at /volume*/homes.  Do not trust the wizard
    # field alone: when the chosen share is "homes" and the
    # subfolder is empty, fill it from SYNOPKG_USERNAME here.
    # The same repair covers upgrades from a stored
    # homes-without-subfolder config.  If the installing user
    # cannot be determined, fall back to the package-named
    # folder instead of presenting homes root as the destination
    # (the data-share grant then names "homes", so the manager
    # shows the destination as not found / not writable until
    # the user picks a folder in the Web UI settings; nothing is
    # written into homes root either way).
    stored = queue_lib.load_settings(layout)
    effective_share = update.get("share_name", stored.get("share_name", ""))
    effective_subdir = update.get(
        "share_subdir", stored.get("share_subdir", ""))
    if effective_share == "homes" and not str(effective_subdir).strip("/"):
        username = (os.environ.get("SYNOPKG_USERNAME") or "").strip()
        if username and "/" not in username and "\\" not in username \
                and username not in (".", ".."):
            update["share_subdir"] = username
        elif share_name:
            # Fresh wizard answer we cannot complete safely.
            update["share_name"] = queue_lib.DEFAULT_SHARE_NAME
            update["share_subdir"] = ""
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
