# Cancelling an object stalls the host into "Timer too close"

**Status: fixed in `exclude_object.py`, verified in the simulator, not yet on a
printer.**

Cancelling an object mid-print — `EXCLUDE_OBJECT NAME=…`, what Mainsail's and
HelixScreen's "cancel this object" buttons send — makes Klipper read the rest of
that object with no motion to pace it. On a printer this ended in an MCU
shutting down with `Timer too close`.

It needs a *cancel*. Merely slicing with objects defined is harmless.

## The chain

1. `EXCLUDE_OBJECT` installs `ExcludeObject` as a `gcode_move` transform.
2. A move inside a cancelled object returns without reaching the toolhead, so
   `virtual_sdcard` is no longer throttled by the lookahead queue.
3. Only moves are skipped. `M106` still runs, and each one queues a fan update,
   which now arrive as fast as the file can be read.
4. One of them ends up scheduled in the MCU's past. The part fan is a soft-PWM
   output on the eboard, the kind of output that failed on the printer.

In `tools/stall-sim` (five runs each, an object of 100,000 moves cancelled
mid-print): with a fan change every 50 moves, three of five shut down; with
none, or with fan changes held while skipping, none did. Exactly where step 4
loses its margin is not known.

Pausing the reactor between skipped moves does not address step 3. In the one
simulator run tried, under its duty-cycle throttle, it left the skip crawling.

## The fix

While moves are being skipped, each fan keeps only the latest speed asked of it
and applies it just before the next move that reaches the toolhead. Only commands
from the file being printed are held, so a cancelled print still turns the fans
off. It wraps
`set_speed_from_command` on every `fan` and `fan_generic`, which `M106`,
`M107` and `SET_FAN_SPEED` all go through.

## What the logs show

A 2.48 MB / 99,854-line Benchy, single object, cancelled from the UI:

| observation | value |
| --- | --- |
| `Excluding object 3DBENCHY.DRC_ID_0_COPY_0` | between `Stats 940.4` and `Stats 946.5` |
| `shutdown … static_string_id=Timer too close` | 979.8 s — **~37 s after the cancel** |
| status-query latency, 1 Hz poll, across that window | **1.30–1.78 s**, never 1.0 s |
| main MCU at the failure | `mcu_awake=0.000 mcu_task_avg=0.000004 gcodein=0` |
| retransmits | eboard `bytes_retransmit=9` (25 by the dump); every other MCU 0 |

The host is not starved of *work* — `gcodein=0`, the main MCU is idle. It is late,
continuously, for 37 s. The shutdown payload is FlashForge's own:
`Eboard close=15 Close_num=3519175851 Temp_waketime=3512776558`.

## What it is not

`EXCLUDE_OBJECT_DEFINE` is not the cost, despite being the line that disappears when
the symptom does. Removing it removes the *precondition* — no object defined means
no object to cancel means no transform — not the work.

Measured on the printer, for a real 9,008-byte / 502-point Benchy `POLYGON`:

| path | cost |
| --- | --- |
| the DEFINE line through the live klippy, HTTP round trip included | **115 ms** |
| the same line, `_process_commands` only | **89.6 ms**, of which `shlex.read_token` is 97% |
| each `EXCLUDE_OBJECT_START` / `_END` (480 of them) | 0.503 ms |
| parse+dispatch throughput on real move lines | 14,134 lines/s, against ~28 moves/s demanded |
| steady-state CPU with the object defined vs not | unchanged (klippy 5.6% vs 5.7%) |

Three full prints of this file with the DEFINE present and no cancel completed
normally, `bytes_retransmit=0`.

`shlex` is nonetheless quadratic in token length, because `read_token` builds tokens
with `self.token += nextchar` and CPython cannot resize an instance attribute in
place (refcount > 1). On the printer a 64,000-character token costs 2,396 ms, of
which 1,880 ms is that one `+=`. It is a real hazard for a plate of many objects or
a very high-point polygon — 129 KB of DEFINE takes 10.4 s — but it is not this bug.
`tools/gcode-bench/` holds the harnesses.

## Reproducing

```sh
work/creator5-sim/venv/bin/python3.12 tools/stall-sim/run.py --cancel-after 15
```

`qa/simulator/test_print_start_stall.py` checks that the fan updates are not
queued while skipping.
