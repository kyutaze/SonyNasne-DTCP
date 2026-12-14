# Shared environment resolution for package scripts.
# DSM provides SYNOPKG_PKGNAME / SYNOPKG_PKGDEST / SYNOPKG_PKGVAR;
# fall back to the standard layout when they are absent.
PKG_NAME="${SYNOPKG_PKGNAME:-@@PACKAGE@@}"
PKG_DEST="${SYNOPKG_PKGDEST:-/var/packages/${PKG_NAME}/target}"
PKG_VAR="${SYNOPKG_PKGVAR:-/var/packages/${PKG_NAME}/var}"
PKG_SHARES="/var/packages/${PKG_NAME}/shares"

# Prefer the bundled Python; fall back to the DSM interpreter so the
# manager (stdlib only) still runs in a skeleton package without the
# rescue engine.
if [ -x "${PKG_DEST}/python/bin/python3" ]; then
    PKG_PYTHON="${PKG_DEST}/python/bin/python3"
else
    PKG_PYTHON="/usr/bin/python3"
fi

export NASNE_RESCUE_TARGET="${PKG_DEST}"
export NASNE_RESCUE_VAR="${PKG_VAR}"
# NASNE_RESCUE_SHARE is left unset: the manager derives
# ${PKG_SHARES}/<share_name from config.json>.  The shares root is
# passed explicitly because SYNOPKG_PKGDEST resolves to
# /volumeX/@appstore/<pkg>, from which shares/ cannot be derived.
export NASNE_RESCUE_SHARES="${PKG_SHARES}"
export PYTHONUTF8=1
# The bundled Python tree was cross-built for a different install
# prefix, so its RPATH does not point at this package.  Resolve the
# bundled shared libraries (libpython, libssl, ...) explicitly.
if [ -d "${PKG_DEST}/python/lib" ]; then
    LD_LIBRARY_PATH="${PKG_DEST}/python/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
    export LD_LIBRARY_PATH
fi
