#!/usr/bin/env bash
# Klipper -- the fork's klippy tree, with c_helper.so built from the chelper
# sources that ship inside it.
#
# THE .so IS BUILT FROM THE TREE THAT SHIPS, and that is the whole reason this
# recipe compiles anything rather than shipping a prebuilt object. cffi
# resolves symbols LAZILY, so a c_helper.so built from older sources than the
# klippy beside it imports cleanly, passes an ABI check, installs, boots --
# and dies at "Unhandled exception during connect" on the printer. That
# happened: a .so built four days before kin_extruder.c gained
# extruder_stepper_free shipped and bricked klippy startup on hardware. One
# source verb means one tree, so the failure is unrepresentable here.
#
# NO CACHE OF ITS OWN. bin/payload.sh kept a $FORK/.version stamp and an
# `is the .so older than any .c` mtime test, both of which pkg_begin's stamp
# replaces -- the stamp is the pinned commit and the toolchain filename, so a
# bump to either rebuilds and nothing else does.
set -euo pipefail
. ./bin/common.sh
. pkgs/lib.sh

pkg_begin klipper || exit 0
pkg_toolchain
pkg_unpack "$KLIPPER_TGZ"

# GitHub's generated tarball wraps the repository in klipper-<sha>/, and the
# unpack keeps that wrapper rather than hiding the shape of the archive behind
# --strip-components -- the same choice pkgs/moonraker makes and for the same
# reason. The guard is bin/payload.sh's, kept: a tarball whose shape changed
# under us would build nothing, which looks like a clean build and a printer
# that cannot move.
_top="klipper-$KLIPPER_VERSION"
[ -f "$PKG_WORK/src/$_top/klippy/chelper/__init__.py" ] || pkg_die \
    "klipper: no klippy/chelper/__init__.py in $(basename "$KLIPPER_TGZ")"

# restart.patch keeps klippy from waiting for ever on the level board after a
# restart that did not reset it. pin-flush.patch sends a pin change made with
# the toolhead idle before the file's next moves are read. --forward: an already
# patched tree is an error, because it means the source was not a fresh unpack
# of the pin.
for _p in "$PKG_DIR"/*.patch; do
    patch -p1 --forward --directory="$PKG_WORK/src/$_top" < "$_p" \
        || pkg_die "$(basename "$_p") does not apply to klipper $KLIPPER_VERSION -- rebase it against the new pin"
done

# VFA_MODE picks one of two experimental fine-wave corrections; unset is the
# ordinary firmware. They live in vfa/, out of the glob above, because each is
# an alternative to the other.
case "${VFA_MODE:-}" in
    '') ;;
    noflash|flash)
        patch -p1 --forward --directory="$PKG_WORK/src/$_top" < "$PKG_DIR/vfa/$VFA_MODE.patch" \
            || pkg_die "vfa/$VFA_MODE.patch does not apply to klipper $KLIPPER_VERSION -- rebase it against the new pin" ;;
    *)  pkg_die "VFA_MODE='$VFA_MODE' -- it is noflash, flash or unset" ;;
esac

# THE LINK LINE IS KLIPPER'S OWN. Every flag below is copied from COMPILE_ARGS
# in klippy/chelper/__init__.py -- what the printer would use if it could
# compile, which it cannot: the stock rootfs has no cc, which is why klippy's
# usual first-run build never happens here. -shared -fPIC and $CC come from
# pkg_build, so the ABI is the wrapper's and not this file's.
PKG_CC_SHARED='-Wall -g -O2 -flto -fwhole-program -fno-use-linker-plugin
               -o klippy/chelper/c_helper.so klippy/chelper/*.c'
pkg_build "$_top"

# Stock ships only a handful of klippy files as an overlay; this is a
# different Klipper generation (v0.13 against FlashForge's v0.12), so the
# WHOLE tree ships -- a half-overwritten mixture is what shipped as
# v20260824-nova-kakhovka and killed klippy at connect with a cffi arg-count
# error. See docs/notes/20-klipper-fork.md.
pkg_stage "$PKG_WORK/src/$_top/klippy" "klipper/klippy"

# Moonraker registers these beside klippy as config_examples and docs when
# Klipper connects. Ship the matching examples and documentation so both
# file roots exist and contain the reference files for this fork.
pkg_stage "$PKG_WORK/src/$_top/config" "klipper/config"
pkg_stage "$PKG_WORK/src/$_top/docs" "klipper/docs"
# _klipper3d builds the upstream website and requires host tools, including
# Bash. It is not reference documentation for the printer.
rm -rf "$PKG_WORK/stage$MODDIR/klipper/docs/_klipper3d"

# The toolchanger extras, ON TOP of the fork's own -- the order stock run.sh
# used, kept because klippy has no search path: it resolves an extra as
# dirname(klippy.py)/extras/<name>.py and nothing else. Being inside the tree
# is the whole reason these can be a package member at all.
#
# NOT gated on BUILD_TOOLCHANGE. An extra is inert until a config section
# instantiates it and those sections are anvil-klipper-config's, where the
# flag still applies -- so gating here bought nothing and cost the mismatch
# that kept these five files on /usr/prog: this recipe had a gate of its own
# and they had a different one, and a package cannot hold files gated
# differently from itself.
for _e in "$PKG_DIR"/payload/klipper/klippy/extras/ff_*.py; do
    pkg_stage "$_e" "klipper/klippy/extras/$(basename "$_e")"
done
# Upstream keeps exclude-object's spatial offsets per extruder but shares the
# retraction maxima and pending adjustment between them. A tool change after
# cancelling an object can therefore attach the old tool's E history to the
# new tool's travel. This complete extra overlays the pinned fork's copy just
# like the ff_ extras above; qa/static/test_exclude_object.py holds the
# multi-extruder regression.
pkg_stage "$PKG_DIR/payload/klipper/klippy/extras/exclude_object.py" \
          "klipper/klippy/extras/exclude_object.py"
# The fork gave RunoutHelper.note_filament_present two extra position
# parameters for its motion sensor. AFC (anvil-afc) wraps that method on the
# sensors it creates and chooses how to call it from its parameter list; the
# fork's four-parameter shape makes it choose wrong. These two overlays keep
# upstream's two-parameter shape and record the positions through
# note_runout_position instead, so the status fields are unchanged.
for _e in filament_switch_sensor.py filament_motion_sensor.py; do
    pkg_stage "$PKG_DIR/payload/klipper/klippy/extras/$_e" \
              "klipper/klippy/extras/$_e"
done

# FLASHFORGE'S OWN chelper, at $MODDIR/prog/stock-chelper and never on klippy's
# path. anvil-link-prog.sh puts it back over /usr/prog/klipper/klippy/chelper
# on a printer whose copy is ours: their c_helper.so is restored by any stock
# flash and the __init__.py declaring its cdefs is not, and the two disagree
# about extruder_set_pressure_advance. It rides in THIS package because it is
# a MIPS object and anvil-core is Architecture: all.
pkg_stage "$PKG_DIR/payload/prog/stock-chelper" "prog/stock-chelper"

# The __pycache__ sweep that used to be here is pkg_ship's now. It was
# written twice, here and in pkgs/moonraker, and the recipe that needed it
# most did not have it: anvil-core stages a directory of .py helpers and was
# shipping bytecode whenever a test had imported one of them.
pkg_ship "klipper" "prog/stock-chelper"

# --------------------------------------------------------------- no gate here
# This recipe checks nothing about the object it just built, and both halves of
# what used to be here left for a reason.
#
# THE ABI -- o32/nan2008/mips32r2, which the kernel answers with ENOEXEC -- is
# asked once now, of the installed filesystem, in qa/replica/test_abi.py. That
# covers both vehicles this tree travels on (the package and the SOFTWARE component
# bin/payload.sh stages) rather than only the one a build.sh can see.
#
# THE SYMBOLS -- every function klippy cdefs, against the .so's dynamic symbol
# table -- went with the test/ tree. cffi resolves lazily, so a .so built from
# older sources than the klippy beside it imports cleanly and dies on the
# printer at connect; that is the failure described at the top of this file.
# What keeps it out is no longer a check but the shape of the recipe: the .so is
# compiled from the chelper sources of the very tree it is about to ship, so a
# .so older than its klippy is not something this build can produce.

pkg_end
