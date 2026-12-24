# Fine-wave (VFA) correction, experimental

Two alternative builds that cancel the fine waves in straight walls. **Both have
run in simulation only, never on a real printer.** Stay at the printer with a
hand near the power switch the first time.

| | `VFA_MODE=noflash` | `VFA_MODE=flash` |
|---|---|---|
| Where | in Klipper | in the mainboard's motor control ("soft motors") |
| Boards flashed | none | the mainboard only |
| Calibration | from a PC | one command on the printer |

Klipper is the same pinned K4FF fork as in the ordinary build, with every
`ff_*` file, plus one patch from `pkgs/klipper/vfa/`. OpenCreator's source is
used for one thing: building `mainBoardGD.hex` (`bin/build-mainboard.sh`).

## Build and install

```sh
VFA_MODE=flash make vendor packages build      # or noflash
```

Copy the one `.tgz` from `work/out/` to a FAT32 stick, plug it in, switch on.
The flash build writes the mainboard last, after everything else is installed.
If that fails, the screen shows FlashForge's mainboard error and the stick gets
`anvil-MAINBOARD-FAILED.txt`: leave the stick in and power-cycle to try again.

The new mainboard firmware keeps the stock 230400 baud, so another build of this
firmware still reaches it. FlashForge's own package writes their firmware back.

## First, on both

`grep MemTotal /proc/meminfo` over SSH. About 470 MB is fine. **With about
225 MB, do not calibrate:** it could crash the printer. Print something small
first; without a calibration the correction is off. Calibrate with an empty bed
and the head you print with on the carriage: `G28`, then `SELECT_TOOL T=<0-3>`,
in that order, because `G28` docks a mounted head. Clicking, grinding, growing hum: switch off.

## flash

1. `G28`, `SELECT_TOOL T=<0-3>`, move X and Y around, then `MCLIB_TIMING`. More than 40 us or any late
   update: `SET_MCLIB_ABSORB ENABLE=0` and do not print with it.
2. `MCLIB_ABSORB_CALIBRATE`: about 7 minutes of moving, plus
   calculation. If the result does not fit, it says so and changes nothing.
3. `MCLIB_TIMING` again, with the same limits.
4. After each power-on: `G28`, `SELECT_TOOL T=<0-3>`, then `MCLIB_ABSORB_TOUCH_UP`.

`SET_MCLIB_ABSORB ENABLE=0` or `1` switches it for a comparison print.

## noflash

On a Linux PC (or WSL) with this checkout, Python 3.12, gcc and make:

```sh
bin/fetch-assets.sh
python3.12 -m venv work/creator5-sim/venv
work/creator5-sim/venv/bin/pip install -r tools/creator5-sim/requirements.txt numpy
VFA_MODE=noflash work/creator5-sim/venv/bin/python tools/creator5-sim/setup.py
work/creator5-sim/venv/bin/python tools/vfa/calibrate_waves.py calibrate waves --printer <IP address>
```

Home, pick up the head and leave the motors on until it is done. The tool copies
the files both ways and names each one to start: type `M23 <file>` and `M24` in
the console. Do not use a Print button: it prepares a print, which homes again.
Without `--printer` it also names what to copy to and from `/usr/data/gcodes`. Put the
resulting `waves/wall_waves.cfg` beside `printer.cfg`, add
`[include wall_waves.cfg]` above the SAVE_CONFIG block and restart Klipper.
After each power-on, home, pick up the head and run it with `check` instead of `calibrate`.

`SET_WALL_WAVES ENABLE=0` or `1` switches it for a comparison print.

After a calibration, do not run the stock vibration (VFA) calibration again: it
changes the motors the correction was measured with.

`check_steps.py` runs Klipper with a made-up wave and compares the motor steps.
