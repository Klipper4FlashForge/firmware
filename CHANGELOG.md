# Changelog

All notable Reforge changes are recorded here. The project is in beta: a
feature can be implemented and replica-tested without yet being validated on
both printer models or through every real-world workflow.

## Unreleased

## v20270101 — 2027-01-01

### Added

- Power-loss recovery. After a power cut or a Klipper shutdown in the middle of
  a print, the printer offers to carry on (`RECOVER_PRINT`). It heats, lifts,
  homes X and Y, picks up the right head and stops above the last printed
  point; you lower the nozzle until it touches the part, and the print goes on.
  See [After a power cut](docs/power-loss.md).

### Changed

- A head still heating at a tool change now heats up in its dock, not outside
  it, so what it oozes stays there. `SELECT_TOOL` takes `MIN_TEMP=` for this.
- Tool changes lift 2 mm (`[AFC] z_hop`) and pull back 0.4 mm of filament in
  the dock (`[ff_toolchange] dock_retract`), returned over the print. Both were
  off. Set either to 0 in `printer.cfg` to turn it off. `dock_unretract` is now
  capped at `dock_retract`, so lowering only the retract no longer stops
  Klipper with a config error.
- HelixScreen is updated to v1.2.0-beta.2-creator5.1 (upstream `main` as of
  2026-12-22, past 1.2.0-beta.2). The Filament panel is now upstream's, with
  its tool chooser. The screen organised by tool is rebuilt as a **Tools**
  Home tile, added from the widget list under Plugins; it has not yet been run
  on a printer. The tool-offset step in the setup wizard stays. A beta.

### Fixed

- `RESTART` no longer hangs Klipper until the printer is switched off and on
  ([#37](https://github.com/Klipper4FlashForge/firmware/issues/37)). A
  `FIRMWARE_RESTART` after a config error could hang the same way; it now takes
  up to 15 seconds longer instead.
- `MCU 'eboard' shutdown: Timer too close` about a second after a tool change
  ([#34](https://github.com/Klipper4FlashForge/firmware/issues/34)). Klipper
  sent the lock motor's current change too late when it was busy reading the
  next moves. It now sends it at once. The last steps of a dock move are also
  sent before Klipper waits for the move, an idea from
  [@nielssedat](https://github.com/nielssedat)'s
  [#35](https://github.com/Klipper4FlashForge/firmware/pull/35).
- `G28` with a head on the carriage after a power cycle no longer stops with
  `Must home axis first`, 10 mm higher on every try. It docks the head, and
  refuses to home Z if the head is still on. By
  [@cph0x00](https://github.com/cph0x00) in
  [#49](https://github.com/Klipper4FlashForge/firmware/pull/49).
- A print no longer refuses to start because an unused head is out of the
  machine: the mounted head is read from its own lock switch. Also
  [#49](https://github.com/Klipper4FlashForge/firmware/pull/49).
- Load, unload, purge and the nozzle clean no longer use the last spool's
  temperature after the material was changed. By
  [@mrjohnson1993](https://github.com/mrjohnson1993) in
  [#51](https://github.com/Klipper4FlashForge/firmware/pull/51).

## v20261212 — 2026-12-12

### Added

- Bed-mesh probing lifts 2 mm above the previous trigger instead of back to one
  fixed height before every point, which shortens `BED_MESH_CALIBRATE`
  noticeably. The first move still goes to Z 5, and a calculated height under
  Z 1 falls back to Z 3. `FF_BED_MESH_STATUS` shows the settings; they are the
  `[ff_bed_mesh]` section of `ff-print-macros.cfg`. Contributed by
  [@nielssedat](https://github.com/nielssedat) in
  [#29](https://github.com/Klipper4FlashForge/firmware/pull/29).
- `ADAPTIVE_MESH` and `DEFINE_PRIME_TOWER_OBJECT` for a slicer profile whose
  start G-code calls them: the mesh is probed only over the objects and the
  prime tower, the first tool is grabbed and the print offset set after it.
  Set `variable_defer_mesh: 1` on `FF_BEFORE_PRINT_START` to have `START_PRINT`
  leave those steps to the file. `ADAPTIVE_MESH_TOGGLE` (a Mainsail tile) turns
  adaptive probing off to load the saved `MESH_DATA` instead. Not on by
  default; nothing changes for a profile that does not call them.
- `printer.ff_print` reports the active plate's prime tower: position, size,
  brim, rotation and measured outline.
- AFC (the AFC-Klipper-Add-On) runs over the toolchanger, one lane per head.
  `SET_MAP` prints any slicer tool number on any head, survives a restart and is
  reset when a print ends; `SET_RUNOUT` names a backup head that takes over when a spool runs
  out mid-print; `SET_SPOOL_ID` gives each head its own Spoolman spool, made
  active whenever that head is picked up. Mainsail's AFC panel and
  HelixScreen's AFC backend drive all three. Installs and loads in the
  replica; not yet run on a printer. See
  [Filament and spools](docs/filament-and-spools.md).
- `AFC_BRUSH` wipes the mounted nozzle on the rubber pad at the front right
  and returns to where it started. Nothing calls it on its own. A
  `[gcode_macro AFC_BRUSH]` of yours in `printer.cfg` replaces the shipped one.
  Not yet run on a printer.
- Gentler return to the print after a tool change: `[AFC] z_hop` lifts the
  old head before it leaves the print and brings the new one back at that
  height, `[ff_toolchange] dock_retract` pulls filament back while the new head
  is still seated in its dock so it does not string, and `dock_unretract`
  gives part of it back once AFC has put the head over the print. All zero as
  shipped, which changes nothing. The Z-hop and in-dock retract came from
  [#29](https://github.com/Klipper4FlashForge/firmware/pull/29) as
  `restore_z_hop`/`restore_retract`; under AFC they keep their effect under
  these names.

### Changed

- HelixScreen is updated to v1.2.0-beta.1-creator5 (upstream 1.2.0-beta.1).
  It brings the upstream Creator 5 fixes from
  [#38](https://github.com/Klipper4FlashForge/firmware/issues/38): its own
  Creator 5 / 5 Pro printer image, correct print-history times, and no stale
  temperatures or position after a Klipper restart. Also new: a tool-offset
  step in the setup wizard and a filament panel organised by tool. A beta;
  not yet run on a printer.
- `START_PRINT` starts heating the bed before the first homing instead of after
  it, so the bed is closer to temperature when the nozzle clean ends.
- XYZ tool calibration now verifies plate removal with two non-contact
  carriage-probe readings before approaching the under-bed station, performs
  that check only once per run, and measures each nozzle at 200 C. Use
  `CALIBRATE_TOOL_OFFSETS TOOL=<n>` for a station plus one-tool run; `TEMP=`
  overrides the calibration temperature.
- AFC is updated to its 2026-09-16 DEV revision and multiple mapping is
  enabled: several slicer T-numbers can now select the same physical head.
  AFC now performs its own Moonraker writes off Klipper's reactor, replacing
  this firmware's `ff_afc` compatibility hook.
- `T0`..`T3` and `M104`/`M109 T<n>` follow AFC's map. The print-start tool
  check, calibration check and nozzle clean act on the heads the map picks.
  `SELECT_TOOL T=<n>` still selects a head by its own number.
- Filament load, unload and the pre-print nozzle clean take a head's
  temperature from AFC's record of what is in it (its own temperature, else
  the material table by its material). The fixed `tool_material` list is
  gone; with no material recorded the clean falls back to the print's
  `NOZZLE=` temperature instead of assuming PLA. AFC heats from the same
  material table.
- The presence switches' runout now belongs to AFC: a backup head, or a
  pause. Clogs still pause through the motion sensors as before.

### Removed

- `INITIALIZE_TOOLCHANGER`, `SET_TOOL_TEMPERATURE`, `VERIFY_TOOL_DETECTED`,
  `SELECT_TOOL_ERROR`, `ASSIGN_TOOL`, `TOOLCHANGE INDEX=`, the
  `RESTORE_AXIS=` parameter and `[ff_toolchange] restore_axis`/`restore_*`
  (see `z_hop` and `dock_retract` above). Nothing sends them with AFC present;
  `SELECT_TOOL T=<n>` on the mounted head replaces `INITIALIZE_TOOLCHANGER`
  as the recovery after an aborted change.
- The `[ff_toolchange]` options `slow_feed`, `release_slow_feed`,
  `grab_pullback`, `grab_retreat_feed`, `release_retreat_feed`, `x_approach`,
  `restore_feed` and `runout_switch_prefix`, with the retuned dock movement. **A
  `printer.cfg` that sets one of them stops Klipper from starting**; delete the
  line.

### Fixed

- The nozzle wipe no longer goes about 3 mm into the pad, and the purge lifts to
  `purge_z` before it runs (it ran at about 7 mm). The stock app's heights are
  bed-frame ones, so `[gcode_macro _FF_FILAMENT] variable_clean_wipe_z` and
  `[ff_pa] line_z` are now plain G-code Z, with no tool offsets subtracted: **if
  your `printer.cfg` sets either, check the value**. Measured by
  [@sjalife](https://github.com/sjalife); the same fixes are in
  [@nielssedat](https://github.com/nielssedat)'s
  [#35](https://github.com/Klipper4FlashForge/firmware/pull/35)
  ([#42](https://github.com/Klipper4FlashForge/firmware/pull/42)). Not yet
  confirmed on a printer.
- HelixScreen and Mainsail can read the toolchanger's configuration again:
  Moonraker answered `403 forbidden by reserved path 'moonraker'` for
  `printer.base.cfg`, every `ff-*.cfg`, `timelapse.cfg` and
  `printer.chamber.cfg`
  ([#38](https://github.com/Klipper4FlashForge/firmware/issues/38)). Restart
  the printer after an `apk upgrade`. These files belong to the firmware and
  are listed read-only, but Moonraker still accepts an upload, delete or rename
  of them from a client that asks for one: put your own settings in
  `printer.cfg`. Not yet run on a printer.
- Heaters no longer lose power for about a second out of every six. Klipper
  switches a heater off when its statistics timer has not reported for 5 s, and
  the fork ran that timer every 6 s; it runs every second again. This showed
  most on the chamber heater, which struggled above 50 °C. Contributed by
  [@libots](https://github.com/libots) in
  [klipper#1](https://github.com/Klipper4FlashForge/klipper/pull/1).
- `PURGE` on a homed printer, run after a print with the part still on the bed,
  no longer docks the head across it: the nozzle wipe lifted only to Z10, and
  now lifts back to the height the head started at before it travels or docks.
  **This does not protect a part after a re-home.** After `G28` the head is low,
  and `PURGE`, `LOAD_FILAMENT` and `UNLOAD_FILAMENT` still home an unhomed
  printer, which moves Z at the middle of the bed and then travels low: clear
  the bed first. The wipe also still lowers the head at the front-right wipe
  spot, where a part reaching that corner can be hit. Not yet run on a printer.
- `LOAD_FILAMENT`, `UNLOAD_FILAMENT` and `PURGE` on an unhomed printer with a
  head on the carriage no longer carry on with the carriage empty: homing docks
  the head, and it is now picked up again. Not yet run on a printer.
- `PURGE` during a pause no longer lowers the head to the wipe pad, which could
  drive it into a tall print. A paused `PURGE` now purges at the chute, skips
  the wipe whatever `WIPE=` says, and says so in the console; check the nozzle
  for a purge string before `RESUME`. `LOAD_FILAMENT`, `UNLOAD_FILAMENT` and
  `PURGE` also refuse a paused printer that is not homed instead of homing it
  with the print on the bed. Not yet run on a printer.
- Cancelling one object mid-print no longer risks a `Timer too close` shutdown.
  Fan changes inside the cancelled object are held, and the latest is applied
  when the print next moves. Not yet confirmed on a printer.
- The filament counter no longer jumps by hundreds of metres, turns negative
  or resets the print time at a tool change
  ([#46](https://github.com/Klipper4FlashForge/firmware/issues/46)). Not yet
  run on a printer.
- `SAVE_CONFIG` asks for one restart instead of two; the second one could
  leave Klipper shut down. Not yet run on a printer.
- When a temperature reading drops faster than a heater can cool, the heater
  fault now names the sensor and its wiring as the thing to check.
- `RESUME` after a filament load in a pause no longer drives the head through
  the docked tools: it goes around them and lowers Z only once over the print
  ([#45](https://github.com/Klipper4FlashForge/firmware/issues/45)). After a
  load or unload the head leaves the purge chute in X, so jogging from there is
  safe too. Simulated; not yet run on a printer.
- `PURGE` without `PURGE_TEMP` heats to the material AFC records in the head
  rather than 220 C. A material the temperature table does not name, such as
  PETG-GF or ABS+, heats like the base material in its name, in `PURGE`,
  `LOAD_FILAMENT`, `UNLOAD_FILAMENT` and the pre-print nozzle clean
  ([#36](https://github.com/Klipper4FlashForge/firmware/issues/36)).
- Starting a print of a large file (about 30 MB and up) no longer shuts the
  mainboard down with `Timer too close`. Print start now reads only the first
  and last 512 KB of the file.
- A toolchange no longer returns to the print with the new head still
  heating. AFC moved the head back over the part as soon as it had grabbed the
  new head, so the nozzle reached temperature above the model and left blobs
  on it. The head now waits at the dock exit for the temperature the file
  already set, then returns. See the upstream report,
  [AFC-Klipper-Add-On #872](https://github.com/AFCProject/AFC-Klipper-Add-On/issues/872).
- The factory XYZ calibration import marker now lives in persistent
  `/usr/data/anvil-data` state, so reinstalling firmware does not reconsider
  or repeat the stock-JSON import. Upgrading migrates the marker from its old
  location before the payload tree is wiped.
- An AFC toolchange (`T0`..`T3`) no longer shuts the printer down with
  "Timer too close" right after the grab. AFC wrote its statistics to
  Moonraker with blocking requests while the moves back to the print were
  queued; the updated AFC runs those writes on its background thread.
- HelixScreen's tool remap sent `ASSIGN_TOOL`, which this firmware refuses.
  With AFC present HelixScreen runs its AFC backend, which remaps through
  `SET_MAP` instead. Not yet confirmed on a printer.

## v20260827f-melitopol — 2026-09-24

### Added

- Fluidd is available beside Mainsail at `http://<printer-ip>:81/`, using the
  same Moonraker API and webcam proxy.
- Custom `*.sh` files in `/usr/data/anvil-data/scripts` run in filename order
  during boot, survive updates, and write `/usr/data/logs/custom-scripts.log`.

### Changed

- The normal boot screen says that Reforge is starting, names Moonraker and
  Klipper while it waits, and advances its progress bar through a complete
  normal boot instead of describing every boot as printer setup.
- Mainsail is updated to 2.19.0. Both web interfaces now return their SPA
  shell for client-side routes while keeping API routes behind Moonraker.
- Filament load and unload use the selected tool's saved material and shorter,
  overridable feed lengths; loading finishes with a retract.
- The X and Y rotation distances are both 40.4.

### Fixed

- Upgrading removes FlashForge's obsolete `[output_pin DC24V_CTL]` section
  when present, before the mod configures PA3 as a heater-following 24 V
  control.
- Object cancellation keeps extrusion and retraction history separate for
  every tool instead of carrying one tool's adjustment into another.

## v20260827e-melitopol — 2026-09-11

### Added

- The installer refuses to install on a printer running FlashForge firmware
  older than 1.9.6, and says to install FlashForge's current firmware first.
  On those releases the board firmware and Klipper do not agree, the MCU never
  connects, and the printer comes up with no Klipper and no screen — which
  looks like a bad flash rather than a mismatch. Nothing is written to the
  printer when the gate refuses: it puts the reason on the panel, leaves
  `anvil-NOT-INSTALLED.txt` on the USB stick, and the printer boots as it did
  before. A version it cannot read is installed on, as before.

### Changed

- Klipper's and Moonraker's config now live in Reforge's own directory,
  `/usr/data/anvil-data/config`, seeded once on the first install with a copy
  of `printer.cfg` and the config files beside it. FlashForge's
  `/usr/data/config` is not written to at all from here on.
- Moonraker's data path moved to `/usr/data/anvil-data`, which is what puts its
  config in that directory — `moonraker.conf` and `moonraker-custom.conf` moved
  with it, and Mainsail's config editor now shows the live files. Prints and
  logs stay in `/usr/data/gcodes` and `/usr/data/logs`; the job-history
  database is moved across once, by the service, while Moonraker is stopped.

  On a printer coming from an older Reforge, whatever that release put in
  `/usr/data/config` stays there — the stock files it replaced were not kept,
  so there is nothing to restore them from. Stock's own installer force-copies
  its `printer.base.cfg` back on every flash, which is what repairs that
  directory.

### Fixed

- Flashing the stock FlashForge package back over Reforge no longer leaves the
  printer with a Klipper config it cannot resolve. `/usr/data` is the data
  partition, so a stock flash does not clean it: the symlinked
  `printer.base.cfg` and the `ff-*.cfg` beside it used to outlive the mod, and
  Klipper treats an `[include]` that points at a removed `/usr/data/anvil` as
  fatal. Calibration and config edits made under Reforge stay in Reforge's
  directory and come back with it; a stock flash returns the machine to the
  `printer.cfg` it had before.
- FlashForge's `chelper` is put back on a printer that took one of the two
  releases whose software component carried our Klipper (`v20260827` and
  `v20260827b`). Those replaced `/usr/prog/klipper/klippy`, and a stock flash
  restores `c_helper.so` but not the `chelper/__init__.py` that declares what
  is in it — ours takes a fourth argument for `extruder_set_pressure_advance`,
  so a printer flashed back to stock failed at the first extruder. The whole
  directory is restored, with `c_helper.so` left newest so their own
  `check_build_code` does not send klippy to a compiler no printer has. Only
  on machines running FlashForge 1.9.7 or older, which is the firmware this
  copy came from; a newer one is left alone.
- A printer that took an earlier release has FlashForge's `klipperDaemon` put
  back for it. That file is the one thing a stock flash cannot restore — their
  package carries no copy — so a machine whose copy was replaced could not be
  returned to stock at all. `anvil-core` now ships FlashForge's own and
  restores it on every install and every `apk upgrade`, so one update is
  enough; owners who have already rolled back are served by the package at
  [Klipper4FlashForge/stock-recovery](https://github.com/Klipper4FlashForge/stock-recovery).
- Going back to stock works again. The mod no longer replaces
  `/usr/prog/klipper/klipperDaemon` with a shim of its own. That link was the
  one thing a stock FlashForge flash could not undo — their package carries no
  `klipperDaemon` to copy over it — so stock's `start.sh`, whose last line is
  `klipperDaemon start`, ran the mod's shim, whose `start` does nothing by
  design. The printer came back from a stock flash with a working screen and
  no Klipper behind it, however many times stock was flashed. Nothing on a
  modded machine called that file: our own `start.sh` replaces stock's and
  asks s6-rc, FlashForge's `firmwareExe` execs only `start.sh`, and Moonraker
  runs with `provider: none`. Printers that already took an earlier release
  still carry the link and are repaired by the package at
  [Klipper4FlashForge/stock-recovery](https://github.com/Klipper4FlashForge/stock-recovery).

## v20260827c-melitopol — 2026-08-27

### Added

- HelixScreen’s Filament page now follows the selected tool for material,
  spool, temperatures, loading, and retracting.
- Installed packages record the Reforge APK feed location for future updates.

### Fixed

- A selected tool with no resolvable heater is logged and ignored instead of
  heating the wrong hotend.

## v20260827d-melitopol — 2026-08-27

### Added

- HelixScreen pressure-advance calibration integration and per-tool Z
  correction selection in the tune overlay.

### Fixed

- Pressure-advance calibration restores the previous heater target, including
  when a sweep fails partway through.
- Calibration documentation now explains that results belong in the slicer’s
  filament profile rather than being saved to `printer.cfg`.

## v20260827-melitopol — 2026-08-27

### Added

- s6-rc supervision for the web stack, camera, Moonraker, Wi-Fi, and related
  services, with readiness checks based on actual service readiness.
- A printer-local CPython 3.13 runtime for Moonraker with working SQLite.
- CPU priority controls that let Moonraker and the camera yield to Klipper.
- HelixScreen settings persistence across firmware updates.

### Changed

- Reforge owns and starts the camera and web stack rather than stock
  `firmwareExe`.
- Startup retries until MCU boards answer and shows boot progress.

## v20260825b-nova-kakhovka — 2026-08-25

### Fixed

- `TOOL_OFFSET_CALIBRATE` no longer shuts Klipper down on completion.

## v20260825-nova-kakhovka — 2026-08-25

### Added

- First-boot import of factory per-unit calibration into Klipper config.
- Toolchanger-aware calibration, status commands, and safe plate checks.
- An update path that preserves the root password and user configuration.

### Fixed

- Release builds can no longer silently fall back to the stock Klipper tree.

## v20260824-nova-kakhovka — 2026-08-24

### Added

- USB packages for Creator 5 and Creator 5 Pro with model guards.
- Current Klipper with Creator 5 toolchanger support, Mainsail, Moonraker,
  HelixScreen, camera streaming, Wi-Fi, and root SSH.
- Stock slicer compatibility through `[ff_print]`, `START_PRINT`, and
  `END_PRINT`, including preparation, mesh loading, nozzle cleaning, tool
  checks, and safe cancellation.
- Tool-aware filament load, unload, purge, runout, and clog handling.
- Automatic pressure-advance calibration and VFA calibration support.
- Timelapse support, signed APK packages, pinned inputs, and Docker plus
  printer-replica QA.

### Known release issue

The original packages were withdrawn because they could install a mixed
Klipper tree. Use the rebuilt release or a later release; see its release note.

## Project start — 2026-08-20

- Initial reverse-engineering notes and USB-installable firmware builder.
