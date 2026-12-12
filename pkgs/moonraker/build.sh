#!/usr/bin/env bash
# Moonraker -- stage the pinned source tree into the prefix.
#
# GitHub's generated tarball wraps everything in moonraker-<ref>/, and what we
# want is the moonraker/ package directory inside it, not the repository root.
# The pin is a tag and GitHub strips its leading "v" from that directory name,
# which ${MOONRAKER_VERSION#v} undoes.
# The unpack keeps the wrapper and the stage reaches through it, rather than
# --strip-components hiding the archive's shape from whoever reads this.
#
# THE PACKAGE SITS ONE LEVEL DOWN, at $MODDIR/moonraker/moonraker, as it does
# in upstream's repository. Moonraker takes the parent of its package as its
# own source directory and refuses all API access below it, to wherever a
# requested path resolves. That parent has to be a directory holding nothing
# but Moonraker: the .cfg files in the config root are links into
# $MODDIR/config, so with $MODDIR as the parent none of them can be read.
#
# tests/ is a sizeable part of the tree and never runs on a printer, so it is
# trimmed here, once, on the way in.
set -euo pipefail
. ./bin/common.sh
. pkgs/lib.sh

pkg_begin moonraker || exit 0
pkg_unpack "$MOONRAKER_TGZ"

_src="$PKG_WORK/src/moonraker-${MOONRAKER_VERSION#v}/moonraker"
# The guard bin/payload.sh has always had, kept: a tarball whose shape changed
# under us would otherwise stage nothing, which looks like a clean build and a
# dead web UI.
[ -f "$_src/moonraker.py" ] || pkg_die \
    "moonraker: no moonraker/moonraker.py in $(basename "$MOONRAKER_TGZ")"

pkg_stage "$_src" "moonraker/moonraker"
rm -rf "$PKG_WORK/stage$MODDIR/moonraker/moonraker/tests"
# Ours, beside the package: the path the service runs.
pkg_stage "$PKG_DIR/payload/moonraker/moonraker.py" "moonraker/moonraker.py"

# moonraker.conf is Moonraker's config -- its socket, its trusted clients and
# its components -- and is meaningless without the server it configures.
#
# It installs to $MODDIR/config, a STAGING directory rather than where
# Moonraker reads it: installer/runFirmwareExe.sh copies $MODDIR/config/* into
# /usr/data/anvil-data/config/, which is Moonraker's config directory as well
# as klippy's -- the service runs moonraker with `-d /usr/data/anvil-data`.
# moonraker.conf is overwritten there on every update and moonraker-custom.conf
# is created once, because a printer reached through a tuned trusted_clients
# block must not lose that access on an update.
pkg_stage "$PKG_DIR/payload/config" "config"

pkg_ship "moonraker" "config"
pkg_end
