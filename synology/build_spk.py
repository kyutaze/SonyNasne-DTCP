#!/usr/bin/env python3
"""Assemble the Synology .spk package.

Inputs (all optional except the in-repo sources):
  --python-tree DIR   extracted spksrc python314 tree (bin/, lib/, ...)
                      for the target architecture; see
                      build_python_tree.sh
  --wheelhouse DIR    directory of .whl files (crossenv + pure) to
                      unpack into the tree's site-packages
  --pydtcpip-src DIR  pydtcpip checkout (pydtcpip/ package + License.txt)

Without a Python tree the result is a skeleton package: the manager
and Web UI run on the DSM-bundled interpreter, but the rescue engine
is absent and the UI says so.  Missing pieces are listed explicitly;
pass --strict to fail instead of building a skeleton.

The .spk is a plain tar: INFO, PACKAGE_ICON*.PNG, package.tgz,
scripts/, conf/, WIZARD_UIFILES/.  package.tgz becomes
/var/packages/<pkg>/target/ on the NAS.
"""

import argparse
import hashlib
import io
import shutil
import struct
import sys
import tarfile
import tempfile
import zipfile
import zlib
from pathlib import Path

SYNOLOGY_DIR = Path(__file__).resolve().parent
REPO_DIR = SYNOLOGY_DIR.parent

# Identifiers (see README.md).  Display name and app ID are final;
# package name, port and version are still provisional.  The shared
# folder is chosen in the install wizard, not preset here.
# Change here + queue_lib.py.
PACKAGE = "nasne-rescue"
DISPLAY_NAME = "nasne 録画吸い出し機"
PORT = 28580
APP_ID = "com.markun.nasne-rescue"
MAINTAINER = "markun"
DEFAULT_VERSION = "0.1.8-0009"
# The runtime user is sc-nasne-rescue (conf/privilege "username"
# = "sc-" + PACKAGE) and must never be renamed: var/ files are
# owned by it, and a rename orphans them under the old owner
# (<=0.1.1 ran as "nasne-rescue"; the 0.1.3 upgrade then failed
# to start on DS216j because manager.log was unwritable).
# If a rename ever becomes unavoidable, ship the migration
# guidance with it: the manager starts anyway (log/pid fall
# back), and the Web UI banner shows the realpath chown command
# (see queue_lib.var_issues / README).

# INFO arch value: DSM wants the platform list of the generic
# toolchain (TC_ARCH in spksrc toolchain/syno-<arch>-7.1/Makefile),
# not the generic arch name.  A bare "armv7" is rejected by Package
# Center as an unsupported platform (seen on DS216j / armada38x).
INFO_ARCH = {
    "armv7": "alpine alpine4k armada370 armada375 armada38x armadaxp monaco",
    "aarch64": "rtd1296 rtd1619b armada37xx",
    "x64": ("apollolake avoton braswell broadwell broadwellnk "
            "broadwellnkv2 broadwellntbap bromolow cedarview denverton "
            "epyc7002 epyc7003 epyc7003ntb geminilake geminilakenk "
            "grantley icelaked kvmx64 purley r1000 r1000nk v1000 v1000nk"),
    "noarch": "noarch",
}

ENGINE_MODULES = [
    "pydtcpip", "aiohttp", "cryptography", "ecdsa", "ifaddr",
    "pydantic", "pydantic_settings", "rich", "typer",
]
ICON_SIZES = [16, 24, 32, 48, 64, 72, 96, 128, 256]
FIXED_MTIME = 1700000000


def substitutions(arch, version):
    return {
        "@@PACKAGE@@": PACKAGE,
        "@@DISPLAY_NAME@@": DISPLAY_NAME,
        "@@PORT@@": str(PORT),
        "@@APP_ID@@": APP_ID,
        "@@MAINTAINER@@": MAINTAINER,
        "@@ARCH@@": INFO_ARCH[arch],
        "@@VERSION@@": version,
    }


def substitute(text, subs):
    for key, value in subs.items():
        text = text.replace(key, value)
    return text


# --------------------------------------------------------------------- icons

def make_png(size):
    """Simple generated icon: navy disc, white ring, red record dot."""
    rows = []
    center = (size - 1) / 2.0
    for y in range(size):
        row = bytearray()
        row.append(0)  # filter: none
        for x in range(size):
            dx, dy = x - center, y - center
            dist = (dx * dx + dy * dy) ** 0.5 / (size / 2.0)
            if dist > 0.98:
                rgba = (0, 0, 0, 0)
            elif dist > 0.86:
                rgba = (240, 240, 245, 255)      # white ring
            elif dist < 0.34:
                rgba = (210, 40, 50, 255)        # red dot
            else:
                rgba = (24, 42, 84, 255)         # navy
            row.extend(rgba)
        rows.append(bytes(row))
    raw = b"".join(rows)

    def chunk(tag, data):
        return (
            struct.pack(">I", len(data)) + tag + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


# -------------------------------------------------------------------- staging

def copy_tree(src, dst):
    shutil.copytree(str(src), str(dst), symlinks=True)


def prune_python_tree(tree):
    """Drop parts of the CPython tree the package does not need."""
    removed = []
    for pattern in ("share/wheelhouse", "lib/python3.*/test",
                    "lib/python3.*/idlelib", "lib/python3.*/tkinter",
                    "lib/python3.*/turtledemo", "lib/python3.*/ensurepip"):
        for path in tree.glob(pattern):
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(str(path))
                removed.append(str(path.relative_to(tree)))
    for path in tree.rglob("__pycache__"):
        if path.is_dir():
            shutil.rmtree(str(path), ignore_errors=True)
    return removed


def find_site_packages(tree):
    candidates = sorted(tree.glob("lib/python3.*/site-packages"))
    return candidates[0] if candidates else None


def install_wheelhouse(wheelhouse, site_packages):
    installed = []
    for wheel in sorted(Path(wheelhouse).glob("*.whl")):
        with zipfile.ZipFile(str(wheel)) as zf:
            for name in zf.namelist():
                # Skip console-script/data payloads; the package runs
                # pydtcpip via `python -m pydtcpip`.
                if ".data/" in name:
                    continue
                zf.extract(name, str(site_packages))
        installed.append(wheel.name)
    return installed


def check_engine(tree):
    missing = []
    python = tree / "python" / "bin" / "python3"
    if not python.exists():
        # Normalize: python3.14 -> python3 symlink
        versioned = sorted((tree / "python" / "bin").glob("python3.*")) \
            if (tree / "python" / "bin").is_dir() else []
        versioned = [p for p in versioned if p.name.count(".") == 1]
        if versioned:
            python.symlink_to(versioned[-1].name)
    if not python.exists():
        missing.append("python/bin/python3 (同梱 Python ツリー)")
        return missing
    site_packages = find_site_packages(tree / "python")
    if site_packages is None:
        missing.append("lib/python3.*/site-packages")
        return missing
    for module in ENGINE_MODULES:
        if not (site_packages / module).exists() and not list(
            site_packages.glob(module + "*.so")
        ):
            missing.append(module)
    return missing


def write_notices(staging, pydtcpip_src):
    lines = [
        "Third-party components bundled in this package",
        "================================================",
        "",
        "Python (PSF License) - https://www.python.org/",
        "  Cross-built with SynoCommunity spksrc (cross/python314).",
        "",
        "pydtcpip (MIT License) - https://github.com/tsukumijima/pydtcpip",
        "  DTCP-IP engine by tsukumijima. License text:",
        "",
    ]
    if pydtcpip_src:
        for name in ("License.txt", "LICENSE", "LICENSE.txt"):
            license_path = Path(pydtcpip_src) / name
            if license_path.exists():
                lines.append(license_path.read_text(encoding="utf-8"))
                break
    lines += [
        "",
        "Python dependencies (aiohttp, cryptography, ecdsa, ifaddr,",
        "pydantic, pydantic-settings, rich, typer, textual and their",
        "transitive dependencies) are bundled as wheels; each wheel's",
        "dist-info directory in site-packages carries its license text.",
        "",
    ]
    (staging / "THIRD_PARTY_NOTICES.txt").write_text(
        "\n".join(lines), encoding="utf-8"
    )


def build_target(staging, args, subs):
    """Populate the package.tgz staging tree; returns missing list."""
    # Manager / worker / UI
    app_dst = staging / "app"
    app_dst.mkdir(parents=True)
    for name in ("manager.py", "worker.py", "queue_lib.py", "ui.html",
                 "postinst.py", "hash_password.py"):
        shutil.copy2(str(SYNOLOGY_DIR / "app" / name), str(app_dst / name))

    # Rescue tool (driver + listing + ts_fix), copied from the repo so
    # the package always ships the same code as tools/dtcpip-rescue.
    rescue_src = Path(args.rescue_dir)
    rescue_dst = app_dst / "rescue"
    rescue_dst.mkdir()
    for name in ("rescue.py", "list_recordings.py", "ts_fix.py"):
        src = rescue_src / name
        if not src.exists():
            raise SystemExit("rescue tool file not found: %s" % src)
        shutil.copy2(str(src), str(rescue_dst / name))

    # DSM desktop UI registration
    ui_dst = staging / "ui"
    (ui_dst / "images").mkdir(parents=True)
    for name in ("config", PACKAGE + ".sc"):
        text = (SYNOLOGY_DIR / "spk" / "ui" / name).read_text(encoding="utf-8")
        (ui_dst / name).write_text(substitute(text, subs), encoding="utf-8")
    for size in ICON_SIZES:
        (ui_dst / "images" / ("%s-%d.png" % (PACKAGE, size))).write_bytes(
            make_png(size)
        )

    # pydtcpip console wrapper (wheel console scripts carry build-time
    # shebangs, so route through the bundled interpreter explicitly).
    bin_dst = staging / "bin"
    bin_dst.mkdir()
    wrapper = bin_dst / "pydtcpip"
    wrapper.write_text(
        "#!/bin/sh\n"
        'BIN_DIR="$(dirname "$0")"\n'
        'LD_LIBRARY_PATH="${BIN_DIR}/../python/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"\n'
        "export LD_LIBRARY_PATH\n"
        'exec "${BIN_DIR}/../python/bin/python3" -m pydtcpip "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)

    # Bundled Python tree + wheels + pydtcpip
    if args.python_tree:
        tree_dst = staging / "python"
        copy_tree(Path(args.python_tree), tree_dst)
        pruned = prune_python_tree(tree_dst)
        if pruned:
            print("pruned from python tree: %s" % ", ".join(pruned))
        site_packages = find_site_packages(tree_dst)
        if site_packages is None:
            raise SystemExit(
                "no lib/python3.*/site-packages in python tree: %s"
                % args.python_tree
            )
        if args.wheelhouse:
            installed = install_wheelhouse(args.wheelhouse, site_packages)
            print("wheels unpacked: %d" % len(installed))
            for name in installed:
                print("  %s" % name)
        if args.pydtcpip_src:
            src_pkg = Path(args.pydtcpip_src) / "pydtcpip"
            if not src_pkg.is_dir():
                raise SystemExit("pydtcpip package not found in %s"
                                 % args.pydtcpip_src)
            if not (src_pkg / "__init__.py").is_file():
                raise SystemExit(
                    "%s is not the pydtcpip package directory "
                    "(no __init__.py); --pydtcpip-src must point at the "
                    "checkout root containing pydtcpip/__init__.py"
                    % src_pkg)
            shutil.copytree(
                str(src_pkg), str(site_packages / "pydtcpip"),
                symlinks=True,
                ignore=shutil.ignore_patterns(
                    ".venv", ".uvtools", ".git", "__pycache__"))
            print("pydtcpip copied from %s" % args.pydtcpip_src)

    write_notices(staging, args.pydtcpip_src)
    return check_engine(staging)


# ------------------------------------------------------------------------ tar

def add_bytes(tar, arcname, data, mode=0o644):
    info = tarfile.TarInfo(arcname)
    info.size = len(data)
    info.mode = mode
    info.mtime = FIXED_MTIME
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    tar.addfile(info, io.BytesIO(data))


def add_tree(tar, root, arc_prefix=""):
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        arcname = arc_prefix + rel
        if path.is_symlink():
            info = tarfile.TarInfo(arcname)
            info.type = tarfile.SYMTYPE
            info.linkname = str(path.readlink()) \
                if hasattr(path, "readlink") else ""
            if not info.linkname:
                import os
                info.linkname = os.readlink(str(path))
            info.mode = 0o777
            info.mtime = FIXED_MTIME
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            tar.addfile(info)
        elif path.is_dir():
            info = tarfile.TarInfo(arcname + "/")
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            info.mtime = FIXED_MTIME
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            tar.addfile(info)
        elif path.is_file():
            data = path.read_bytes()
            mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
            add_bytes(tar, arcname, data, mode=mode)


def make_package_tgz(staging):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz",
                      format=tarfile.PAX_FORMAT) as tar:
        # tarfile gzip header mtime is not controllable via w:gz in all
        # versions; content determinism is enough here.
        add_tree(tar, staging)
    return buffer.getvalue()


def build_spk(args):
    subs = substitutions(args.arch, args.version)
    with tempfile.TemporaryDirectory(prefix="nasne-rescue-spk-") as tmp:
        staging = Path(tmp) / "target"
        staging.mkdir()
        missing = build_target(staging, args, subs)
        package_tgz = make_package_tgz(staging)

        info_text = substitute(
            (SYNOLOGY_DIR / "spk" / "INFO.template").read_text(encoding="utf-8"),
            subs,
        )
        checksum = hashlib.md5(package_tgz).hexdigest()
        info_text += 'checksum="%s"\n' % checksum

        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(str(out_path), "w",
                          format=tarfile.PAX_FORMAT) as tar:
            add_bytes(tar, "INFO", info_text.encode("utf-8"))
            add_bytes(tar, "PACKAGE_ICON.PNG", make_png(64))
            add_bytes(tar, "PACKAGE_ICON_256.PNG", make_png(256))
            add_bytes(tar, "package.tgz", package_tgz)
            for script in sorted((SYNOLOGY_DIR / "spk" / "scripts").iterdir()):
                text = substitute(script.read_text(encoding="utf-8"), subs)
                add_bytes(tar, "scripts/" + script.name,
                          text.encode("utf-8"), mode=0o755)
            for conf in sorted((SYNOLOGY_DIR / "spk" / "conf").iterdir()):
                text = substitute(conf.read_text(encoding="utf-8"), subs)
                add_bytes(tar, "conf/" + conf.name, text.encode("utf-8"))
            wizard_dir = SYNOLOGY_DIR / "spk" / "WIZARD_UIFILES"
            for wizard in sorted(wizard_dir.iterdir()):
                text = substitute(wizard.read_text(encoding="utf-8"), subs)
                mode = 0o755 if wizard.name.endswith(".sh") else 0o644
                add_bytes(tar, "WIZARD_UIFILES/" + wizard.name,
                          text.encode("utf-8"), mode=mode)

    size = out_path.stat().st_size
    print("built %s (%.1f MiB, arch=%s, version=%s)"
          % (out_path, size / 1048576.0, args.arch, args.version))
    if missing:
        print("WARNING: rescue engine incomplete; missing:")
        for item in missing:
            print("  - %s" % item)
        print("This is a skeleton package: manager/UI only.")
        if args.strict:
            return 1
    else:
        print("rescue engine: complete (python + %s)"
              % ", ".join(ENGINE_MODULES))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build the .spk package")
    parser.add_argument("--arch", default="armv7",
                        choices=sorted(INFO_ARCH),
                        help="generic arch name; INFO arch is written as "
                             "the platform list for that toolchain")
    parser.add_argument("--version", default=DEFAULT_VERSION)
    parser.add_argument("--python-tree",
                        help="extracted spksrc python314 tree directory")
    parser.add_argument("--wheelhouse",
                        help="directory of dependency .whl files")
    parser.add_argument("--pydtcpip-src",
                        help="pydtcpip checkout directory")
    parser.add_argument("--rescue-dir",
                        default=str(REPO_DIR / "tools" / "dtcpip-rescue"))
    parser.add_argument("--out",
                        default=str(SYNOLOGY_DIR / "dist"
                                    / ("%s-%s-%s.spk"
                                       % (PACKAGE, DEFAULT_VERSION, "armv7"))))
    parser.add_argument("--strict", action="store_true",
                        help="fail if the rescue engine is incomplete")
    args = parser.parse_args(argv)
    return build_spk(args)


if __name__ == "__main__":
    sys.exit(main())
