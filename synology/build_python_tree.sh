#!/bin/bash
# Build the bundled Python tree (interpreter + dependency wheels) for
# one DSM architecture with SynoCommunity spksrc, then assemble the
# final .spk with build_spk.py.
#
# Usage:
#   ./build_python_tree.sh [arch] [work-dir] [pydtcpip-src]
#     arch         spksrc arch name (default: armv7; DSM 7.1 toolchain)
#     work-dir     build area (default: ./build-spksrc)
#     pydtcpip-src pydtcpip checkout to bundle (required for a
#                  complete package; without it a skeleton .spk with
#                  Python but no engine is produced and reported)
#
# Requirements: Docker, network access (spksrc clone, toolchain and
# source downloads, PyPI).  First run downloads several GB and cross-
# compiles CPython plus Rust/C wheels; expect tens of minutes on a
# 4-core machine.  Re-runs reuse the spksrc work directories.
#
# What it does:
#   1. clone spksrc (shallow) into <work-dir>/spksrc
#   2. install spksrc-recipe/ as spk/nasnerescuepy (wheelhouse recipe)
#   3. docker: make -C spk/python314     arch-<arch>-7.1
#   4. docker: make -C spk/nasnerescuepy arch-<arch>-7.1
#   5. extract python314 package.tgz -> <work-dir>/python-tree
#      extract wheelhouse from nasnerescuepy package.tgz
#        -> <work-dir>/wheelhouse
#   6. build_spk.py --python-tree ... --wheelhouse ... [--pydtcpip-src]
# Note: re-running in the same work-dir can fail at the recipe
# re-install step (root-owned work-<arch>-7.1 from docker). For a
# re-assembly only, re-run build_spk.py with the extracted
# python-tree/wheelhouse instead.
set -euo pipefail

ARCH="${1:-armv7}"
case "${ARCH}" in
    armv7|aarch64|x64) ;;
    *) echo "unknown arch: ${ARCH}" >&2; exit 1 ;;
esac
WORK_DIR="${2:-$(pwd)/build-spksrc}"
PYDTCPIP_SRC="${3:-}"
SYNOLOGY_DIR="$(cd "$(dirname "$0")" && pwd)"
SPKSRC_DIR="${WORK_DIR}/spksrc"

mkdir -p "${WORK_DIR}"
if [ ! -d "${SPKSRC_DIR}/.git" ]; then
    git clone --depth 1 https://github.com/SynoCommunity/spksrc.git "${SPKSRC_DIR}"
fi

# Wheelhouse recipe (icon borrowed from the python314 package).
rm -rf "${SPKSRC_DIR}/spk/nasnerescuepy"
cp -r "${SYNOLOGY_DIR}/spksrc-recipe" "${SPKSRC_DIR}/spk/nasnerescuepy"
cp "${SPKSRC_DIR}/spk/python314/src/python3.png" \
   "${SPKSRC_DIR}/spk/nasnerescuepy/src/python3.png"

docker pull ghcr.io/synocommunity/spksrc

run_make() {
    local pkg="$1"
    echo "=== make -C spk/${pkg} arch-${ARCH}-7.1 ==="
    docker run --rm --platform=linux/amd64 \
        -v "${SPKSRC_DIR}:/spksrc" -w /spksrc \
        -e TAR_CMD="fakeroot tar" \
        ghcr.io/synocommunity/spksrc \
        make -C "spk/${pkg}" "arch-${ARCH}-7.1"
}

run_make python314
run_make nasnerescuepy

# Extract the Python tree and the wheelhouse from the built .spk files.
rm -rf "${WORK_DIR}/python-tree" "${WORK_DIR}/wheelhouse" \
       "${WORK_DIR}/extract-python" "${WORK_DIR}/extract-wheels"
mkdir -p "${WORK_DIR}/python-tree" "${WORK_DIR}/wheelhouse" \
         "${WORK_DIR}/extract-python" "${WORK_DIR}/extract-wheels"

python_spk="$(ls -t "${SPKSRC_DIR}"/packages/python314_"${ARCH}"-7.1_*.spk | head -1)"
wheels_spk="$(ls -t "${SPKSRC_DIR}"/packages/nasnerescuepy_"${ARCH}"-7.1_*.spk | head -1)"
echo "python spk: ${python_spk}"
echo "wheels spk: ${wheels_spk}"

tar -xf "${python_spk}" -C "${WORK_DIR}/extract-python" package.tgz
tar -xzf "${WORK_DIR}/extract-python/package.tgz" -C "${WORK_DIR}/python-tree"

tar -xf "${wheels_spk}" -C "${WORK_DIR}/extract-wheels" package.tgz
tar -xzf "${WORK_DIR}/extract-wheels/package.tgz" -C "${WORK_DIR}/extract-wheels"
# Wheelhouse location inside the staging tree (share/wheelhouse).
find "${WORK_DIR}/extract-wheels" -name '*.whl' \
    -exec cp {} "${WORK_DIR}/wheelhouse/" \;
# Pure-Python wheels are not in the spksrc wheelhouse (online mode
# records them in requirements-pure.txt for postinst download).
# Fetch the pinned wheels from PyPI so the final package is complete
# offline; they are platform-independent py3-none-any wheels.
python3 -m pip download --no-deps -d "${WORK_DIR}/wheelhouse" \
    -r "${SYNOLOGY_DIR}/spksrc-recipe/src/requirements-pure.txt"
echo "wheels: $(ls "${WORK_DIR}/wheelhouse" | wc -l)"

BUILD_ARGS=(
    --arch "${ARCH}"
    --python-tree "${WORK_DIR}/python-tree"
    --wheelhouse "${WORK_DIR}/wheelhouse"
    --out "${SYNOLOGY_DIR}/dist/nasne-rescue-${ARCH}.spk"
)
if [ -n "${PYDTCPIP_SRC}" ]; then
    BUILD_ARGS+=(--pydtcpip-src "${PYDTCPIP_SRC}")
fi
python3 "${SYNOLOGY_DIR}/build_spk.py" "${BUILD_ARGS[@]}"
