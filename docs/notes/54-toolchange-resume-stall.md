# Short moves after a toolchange stall the host into "Timer too close"

**Status: fixed by `pkgs/klipper/step-supply.patch`, verified in the simulator,
not yet on a printer.**

A print stopped seconds after a T0 → T2 change, nearly an hour in, with
`Timer too close` on the mainboard and the eboard. The host had been healthy up
to then: 2.0–2.6 s of moves buffered, about 25% CPU, no retransmits.

## The chain

1. A toolchange ends with a travel back from the dock, about 0.35 s long, and
   then the file goes on. The dock and grab switches are `[gcode_button]`s:
   while the change holds the G-code lock their scripts wait for it, so
   `virtual_sdcard` steps aside for 0.1 s before its next line.
2. In that pause Klipper decides no more moves are coming and starts the travel.
   From then on only a background timer sends its steps, and it kept them 0.2 to
   0.4 s ahead.
3. `virtual_sdcard` then dispatches a whole 8 KB block without letting any timer
   run. Around 300 support moves of a millimetre or so fit in one, and
   this host needs 0.3–0.5 s for them.
4. The travel's last steps were due at print time 3546.114 and had been sent up
   to 3546.07. The rest went out about 85 ms too late.

It takes short moves right after the travel, falling badly against the
8 KB blocks, which is why most changes in the same print were fine.

A second, smaller gap is next to it. From a standstill the first move is due
0.25 s ahead, but Klipper worked out the whole queue, up to 2 s of moves, before
sending the first step.

## The fix

Both are in the fork's `toolhead.py`:

- `BGFLUSH_LOW_TIME` 0.2 → 0.7 s: the background timer keeps steps 0.7–0.9 s
  ahead, longer than one block takes. Upstream Klipper has since moved the same
  way (0.45–0.70 s).
- `MOVE_SLICE_TIME`, 50 ms: from a standstill, steps go out as they are worked
  out instead of after the whole queue. Normal printing does not take this path.

Neither is enough alone: see below. The patch belongs in the fork; drop it when
a new pin carries it.

## What the simulator shows

`tools/stall-sim` at `--cpu 2.1`, from the 0.012 s of CPU the print's T0 section
takes here against 0.57 s on the printer. Eight toolchanges a run; the margin is
how early the most critical steps were sent.

| build | runs that shut down | least step margin |
| --- | --- | --- |
| without the patch | 6 of 6 | −0.29 to −0.04 s |
| only `BGFLUSH_LOW_TIME` | 1 of 2 (see below) | 0.36 s, but only 0.01 s at a start |
| only `MOVE_SLICE_TIME` | 2 of 2 | −0.23 to −0.03 s |
| both | 0 of 9 | 0.14 to 0.26 s |
| both, CPU another 20% slower | 0 of 2 | 0.22 s |

The section of the real print, over eight alignments against the 8 KB blocks,
never gave `Timer too close` in 56 patched runs; unpatched, 5 of 15 did.

The moves themselves do not change. Decoded from the commands the MCU received
for that section, all four motors take the same steps in the same order with and
without the patch, never more than one step apart from each other. The cost is a
standstill of about 0.25 s where a travel ends just as the next move arrives:
those steps are already sent, so the next move has to start later.

Two things the simulator has to get right, or it fails with the patch as well:

- Only klippy's main thread may be slowed. Slowing the thread that talks to the
  MCU as well raises the reply time to 15–36 ms, where the printer's log never
  shows more than 1 ms, and steps sent in time arrive late.
- Linux pauses the MCU process for 2–6 ms now and then. That gave
  `Stepper too far in past`, including the one shutdown above with only
  `BGFLUSH_LOW_TIME`; the simulated MCU now lets it pass.

```sh
work/creator5-sim/venv/bin/python3.12 tools/stall-sim/run.py \
    --resume toolchange --cpu 2.1 --watch 48 [--unpatched]
```
