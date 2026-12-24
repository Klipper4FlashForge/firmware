#!/usr/bin/env bash
# mainBoardGD.hex for the VFA_MODE=flash package: OpenCreator's firmware for
# the GD32H737 mainboard plus the wave absorber.
#
# mainboard.patch is the absorber. mainboard-link.patch keeps FlashForge's
# 230400 baud, so any Klipper config written for the stock board also reaches
# this one, and paces the calibration records so none is dropped.
#
# OpenCreator's own build script does the work and checks its result: clock,
# flash layout, pins, constants and the commands Klipper needs.
set -euo pipefail
. "$(dirname "$0")/common.sh"

OUT="$ROOT/work/mainboard"
SRC="$ROOT/work/.mainboard-src"
rm -rf "$OUT" "$SRC"
mkdir -p "$SRC"
[ -f "$OPENCREATOR_TGZ" ] || { echo "no $OPENCREATOR_TGZ -- run VFA_MODE=flash make vendor" >&2; exit 1; }
tar -xzf "$OPENCREATOR_TGZ" -C "$SRC" --strip-components=1

cd "$SRC"
# The board reports the commit it was built from, so there has to be one, and
# fixed dates make the same sources give the same file.
export GIT_AUTHOR_DATE='2026-01-01T00:00:00Z' GIT_COMMITTER_DATE='2026-01-01T00:00:00Z'
git init -q
git config core.abbrev 9
git config user.name build
git config user.email build@localhost
for p in mainboard mainboard-link; do
    git apply "$ROOT/pkgs/klipper/vfa/$p.patch"
done
git add -A
git commit -qm "OpenCreator $OPENCREATOR_VERSION with the wave absorber"
python3 scripts/build_c5_update.py build --board mainBoardGD --output-dir "$OUT" > "$SRC/build.log" 2>&1 || {
    tail -40 "$SRC/build.log" >&2; exit 1; }

for want in mclib_set_absorb mclib_set_absorb_line mclib_query_absorb mclib_query_timing; do
    grep -q "$want " "$OUT/klipper.dict" || { echo "mainBoardGD.hex has no $want command" >&2; exit 1; }
done
grep -q '"SERIAL_BAUD":230400' <(tr -d ' ' < "$OUT/klipper.dict") || {
    echo "mainBoardGD.hex does not talk at 230400" >&2; exit 1; }

( cd "$OUT" && md5sum mainBoardGD.hex > mainBoardGD.md5 )
echo ">> mainboard firmware: $(cat "$OUT/mainBoardGD.md5")"
