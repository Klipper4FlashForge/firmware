# After a shutdown: SAVE_CONFIG, and the G28 that can never finish

Three separate defects line up into one bad morning. They are written down together because
on the machine they appear as one story: an unexpected heater fault, then a save that kills
klippy, then a reference run that cannot complete — and five attempts later the carriage is
5 cm above the plate with the tool still on it.

Measured on a Creator 5 Pro, 2026-12-11, from `printer.log` and the fork's own source.

## 1. SAVE_CONFIG requested two restarts and could only ever crash

`klippy/configfile.py::cmd_SAVE_CONFIG` ended with:

```python
gcode.request_restart('firmware_restart')
gcode.request_restart('restart')
```

`request_restart()` is not a fire-and-forget: it sends `gcode:request_restart`, then
`toolhead.dwell(0.5)` and `toolhead.wait_moves()`, and only then `printer.request_exit()`,
which ends the reactor. The **second** call therefore entered its dwell/wait phase on a
reactor that was already stopping, the gcode greenlet was killed inside it, and the command
died with a `GreenletExit`:

```
SAVE_CONFIG to '/usr/data/anvil-data/config/printer.cfg' (backup in ...)
Attempting MCU 'mcu' reset command        <- post-run of the FIRST restart
...
webhooks client 1970815944: Disconnected
Internal error on command:"SAVE_CONFIG"
  File "klippy/configfile.py", line 410, in cmd_SAVE_CONFIG
    gcode.request_restart('restart')
  File "klippy/gcode.py", line 339, in request_restart
    toolhead.wait_moves()
  File "klippy/toolhead.py", line 503, in wait_moves
greenlet.GreenletExit
```

So **every** SAVE_CONFIG on this firmware — every PID calibration, every tool offset, every
mesh — ended in a shutdown plus a machine that needed the mains switch. Fixed in the klipper
fork: one request, `firmware_restart` (the level board on `/dev/ttyS7` does not come back
from a host-only restart), and `request_restart()` itself now ignores a second request
instead of parking a greenlet on a dying reactor. See `20-klipper-fork.md` for how the pin
works: this is a `KLIPPER_VERSION` bump in `versions.env`, not a patch on the printer.

## 2. verify_heater cannot tell a bad sensor from a cold heater

`[verify_heater]` on this fork hardcodes 20 s gain time and `max_error: 120` for extruders.
The reported fault was:

```
Heater extruder3 not heating at expected rate
Transition to shutdown state: Heater extruder3 not heating at expected rate
```

The temperatures around it, all four nozzles at target 250 and three of them already being
turned off:

| t | extruder (T0) | extruder1 | extruder2 | extruder3 |
|---|---|---|---|---|
| 299.4 | 159.9 (off) | 179.1 (off) | 249.9 | 250.5 |
| 305.4 | 152.2 (off) | 170.5 (off) | 250.6 → target 0 | **251.4** |
| 311.4 | 145.2 (off) | 162.4 (off) | 241.0 (off) | **217.5** |
| 317.4 | 138.5 | 154.8 | 229.3 | **210.6** |
| 323.4 | 135.0 | 151.1 | 222.7 | **260.0** |

A heater-off hotend on this machine cools at 1.6–1.9 K/s. T3's reading fell **34 K in 6 s
while its target was still 250**, then **rose 49 K in the next 6 s**. Nothing physical does
that; a 40 W cartridge cannot add 8 K/s to a block and a sensor cannot lose 5.7 K/s with the
heater on. That is a thermistor/connector/ADC fault, and `verify_heater` — which accumulates
`(target - hysteresis) - temp` per second — crossed `max_error` a few seconds later and shut
the printer down. **The shutdown is correct** (a heater fighting a sensor that reads low is a
fire risk); only the message was wrong, and it sent the operator to clean a nozzle.

Fork fix: `verify_heater` remembers the worst per-sample drop and, when it exceeds what a
block can physically do (5 K/s for an extruder, 1 K/s for bed/chamber), says so in the fault
message. The check itself is untouched.

**Action on the machine:** reseat T3's thermistor at the eheaterboard and at the toolhead.
Verification without moving anything: heat T3 alone to 120 °C and watch
`printer.extruder3.temperature` — a jump of more than a few K between two consecutive
1 s samples while nobody touches a fan is the cable, not the heater.

## 3. G28 after a power cycle: the dock needs a Z datum

`[safe_z_home]` on this fork lifts 10 mm blindly before X/Y homing (so the nozzle cannot
drag) and ends that block with `toolhead.get_kinematics().clear_homing_state("z")`. From
then on `corexy._check_endstops()` refuses **every** move that carries a Z word — and
`gcode_move` puts the whole position into every `G1`, so a pure X/Y dock move carries one.

The wrapper was:

```
G28.1 X Y          # blind lift, then Z unreferenced
TOOLCHANGE_PARK    # dies: "Must home axis first: 21.000 -0.013 10.026 [0.000]"
G28.1 Z            # never reached
```

The macro aborted with the tool still on the carriage, Z still unreferenced, and no message
the operator could act on: the fork's `homing.py` reports the blind lift's missing trigger
only as `samll_safe_z_002 No trigger on probe after full movement` and continues. Every retry
repeated the lift, so five attempts left the nozzle ~5 cm above the plate — which is exactly
the air gap the operator found.

Fixed in `ff-toolchange.cfg`: the sequence is now three macros, one per step, because a
`gcode_macro` body is rendered in full before any of it runs — a check can only see what the
*previous macro* did.

1. `G28` — refuses an unknown tool state, homes X/Y, hands over.
2. `_FF_DOCK_BEFORE_Z` — requires X/Y to be referenced, declares the height the blind lift
   produced (`SET_KINEMATIC_POSITION Z=<current>`) so the X-only dock travel is legal,
   parks, hands over.
3. `_FF_HOME_Z_EMPTY` — refuses to home Z while any tool is still mounted, then homes Z.

`qa/static/test_g28_wrapper.py` renders all three bodies with Klipper's own Jinja delimiters and pins
the order: Z homing is unreachable with a tool mounted, and the old silent sequence cannot come back.

### A macro name with a digit cannot be called

The first version called the steps `_FF_G28_DOCK` / `_FF_G28_Z_HOME`. On the machine that produced

```
T3 is mounted -- docking it before homing Z
samll_safe_z_002 No trigger on probe after full movement
Unknown command:"_FF_G28"
```

Klipper's word parser (`args_r = re.compile('([A-Z_]+|[A-Z*])')`) splits a line into words *before* the
command lookup, so a macro whose name has a digit beyond the `M`/`G`/`T<n>` form is truncated at the digit
and reported as an unknown command — after the motion of the earlier steps has already happened. Names are
therefore `_FF_DOCK_BEFORE_Z` and `_FF_HOME_Z_EMPTY`. A test that renders the macro body cannot see this;
only the printer can.

### Verified on the machine (2026-12-11)

Before: `Must home axis first: 21.000 -0.013 10.026 [0.000]` three times, `homed_axes ''`, T3 still on the
carriage. After the fix, one `G28`, in this order:

```
T3 is mounted -- docking it before homing Z
samll_safe_z_002 No trigger on probe after full movement
SET_KINEMATIC_POSITION pos=0.000,-0.025,10.000 set_homed=xyz clear_homed=
manual_stepper gear_stepper: endstop triggered
home_rails: sample 1 trig_pos={'stepper_z': -62363}
```

`homed_axes` afterwards `xyz`, position (130, 130, 10), `ff_toolchange.current_tool` −1 ("all docks
occupied, nothing grabbed"). The blind lift's swallowed no-trigger is the second line and is expected —
it is an upward move.

Run with the **PEI plate off** (the operator's rig at the time), so this Z datum belongs to the bare bed and
sits roughly a plate thickness lower than a normal one. That is fine for a standstill and it does not
invalidate the sequence test -- the probe triggers on the bed, not on the sheet -- but the next print start
must home Z again with the plate on, and the `MESH_DATA` profile the boot macro had just loaded was measured
with the plate on and is stale for a bare bed.

Note for the next shutdown: a `FIRMWARE_RESTART` **did** bring the level board back on this run (the
post-run path resets the MCUs and runs `/usr/prog/bin/wakeup_level`), so the power cycle is not
unconditional after every restart — check `klippy_state` before reaching for the switch.


## What still needs the mains switch, and what does not

- A klippy shutdown needs `FIRMWARE_RESTART`; on this machine that is fine for the level
  board *only because* the post-run path runs `/usr/prog/bin/wakeup_level`. A host-only
  `RESTART` neither resets the board nor runs that tool, so the board keeps running
  (`pkgs/klipper/restart.patch`).
- A failed `SAVE_CONFIG` no longer happens, so a calibration no longer costs a power cycle.
- If Z is unreferenced and a tool is mounted, `G28` now stops with a message naming the tool
  instead of crawling 10 mm per attempt.
