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

# Delete package-private data (queue, settings, registered
# credentials, logs) on a genuine uninstall, matching the
# uninstall wizard text.  DSM 7 keeps the var directory
# (@appdata/<pkg>) across uninstall by itself, so deleting is
# the package's own job.  Called from both preuninst and
# postuninst: at postuninst time the /var/packages/<pkg>/var
# symlink (and possibly SYNOPKG_PKGVAR) may already be gone,
# which made the v0.5.2 postuninst-only deletion silently miss
# on DS216j.  preuninst runs while everything still exists;
# postuninst is a second, idempotent pass.
#
# Guard: an upgrade also runs the uninst scripts, so deletion
# happens only when DSM reports SYNOPKG_PKG_STATUS=UNINSTALL.
# Anything else (including unset) keeps the data.
#
# The uninstall wizard (WIZARD_UIFILES/uninstall_uifile) offers
# delete (wizard_delete_data, preselected) vs keep
# (wizard_keep_data); DSM passes the answers as environment
# variables.  Only an explicit wizard_keep_data=true keeps the
# data for a later reinstall.  Every other case -- the delete
# choice, or no wizard at all (synopkg CLI uninstall, variables
# unset) -- deletes, preserving the pre-choice behaviour.
#
# Only contents of the var directory are removed; the
# destination shared folder and rescued files live outside var/
# and are never touched.  Plain rm -rf on the contents is used
# instead of find -delete, whose availability depends on the
# BusyBox build.  Symlinks inside var/ are removed as links.
delete_var_contents() {
    [ "${SYNOPKG_PKG_STATUS:-}" = "UNINSTALL" ] || return 0
    if [ "${wizard_keep_data:-}" = "true" ]; then
        if [ -n "${SYNOPKG_TEMP_LOGFILE:-}" ]; then
            echo "nasne-rescue: keeping package data in ${PKG_VAR} (uninstall, wizard_keep_data=true)" \
                >> "${SYNOPKG_TEMP_LOGFILE}" 2>/dev/null || true
        fi
        return 0
    fi
    _var="${PKG_VAR}"
    # Resolve the symlink to the real @appdata directory while
    # it still exists, so deletion cannot miss through a link
    # DSM removes first.
    if [ -L "${_var}" ]; then
        _real="$(readlink "${_var}" 2>/dev/null || true)"
        case "${_real}" in
            /*) _var="${_real}" ;;
            ?*) _var="$(dirname "${PKG_VAR}")/${_real}" ;;
        esac
    fi
    # Fall back to scanning volumes for the real directory if
    # the resolved path does not exist (postuninst after DSM
    # removed the package links).
    if [ ! -d "${_var}" ]; then
        for _cand in /volume*/@appdata/"${PKG_NAME}"; do
            if [ -d "${_cand}" ]; then
                _var="${_cand}"
                break
            fi
        done
    fi
    case "${_var}" in
        */@appdata/"${PKG_NAME}"|/var/packages/"${PKG_NAME}"/var)
            ;;
        *)
            # Unexpected var location: refuse to delete blindly.
            return 0
            ;;
    esac
    [ -d "${_var}" ] || return 0
    if [ -n "${SYNOPKG_TEMP_LOGFILE:-}" ]; then
        echo "nasne-rescue: deleting package data in ${_var} (uninstall)" \
            >> "${SYNOPKG_TEMP_LOGFILE}" 2>/dev/null || true
    fi
    rm -rf "${_var:?}/"* "${_var:?}/".[!.]* "${_var:?}/"..?* 2>/dev/null || true
}
