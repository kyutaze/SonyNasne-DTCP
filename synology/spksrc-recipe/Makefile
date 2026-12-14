# Local spksrc recipe: builds the pydtcpip dependency wheelhouse
# (crossenv native wheels + pure wheels) for the bundled Python tree.
# Copy this directory to <spksrc>/spk/nasnerescuepy/ and run
#   make -C spk/nasnerescuepy arch-armv7-7.1
# inside the spksrc Docker image.  See ../build_python_tree.sh.
SPK_NAME = nasnerescuepy
SPK_VERS = 1.0
SPK_REV = 1
SPK_ICON = src/python3.png

PYTHON_PACKAGE = python314
WHEELS = src/requirements-crossenv.txt src/requirements-pure.txt
# No WHEELS_OFFLINE: pure wheels are downloaded from PyPI as-is.
# With offline mode spksrc builds them from sdist in crossenv, which
# fails for backends not present there (annotated-doc needs pdm).
# Only the wheelhouse output is used, so offline install semantics
# do not matter here.

MAINTAINER = local
DESCRIPTION = Wheelhouse for nasne rescue package (local build only).
DISPLAY_NAME = nasne rescue wheels
STARTABLE = no

HOMEPAGE = https://example.invalid/
LICENSE = MIT

SERVICE_SETUP = src/service-setup.sh

include ../../mk/spksrc.common.mk

# pydantic-core / cryptography build through maturin (Rust).
MIN_RUSTC_VERSION = 1.88
MIN_RUSTC_BINUTILS_VERSION = 2.30

DEPENDS += cross/openssl3
WHEELS_CFLAGS += [cryptography] -I$(PYTHON_STAGING_INSTALL_PREFIX)/$(PYTHON_INC_DIR)
# OpenSSL is built into the python314 staging tree (cross/python314
# depends on it); OPENSSL_STAGING_INSTALL_PREFIX locates it via
# PKG_CONFIG_LIBDIR.  Pointing at this package's own staging fails:
# the meta staging reuse leaves no libssl there.
ENV += OPENSSL_LIB_DIR=$(OPENSSL_STAGING_INSTALL_PREFIX)/lib/
ENV += OPENSSL_INCLUDE_DIR=$(OPENSSL_STAGING_INSTALL_PREFIX)/include/

include ../../mk/spksrc.spk-meta.mk
