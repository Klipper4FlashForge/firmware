# After a power cut

If the power goes, or Klipper shuts down, in the middle of a print, Reforge can
carry on from about where it stopped. **This has not been tried on a real
printer yet.** Stay beside the printer the first time.

Leave the part on the bed. If it has come loose, start the print again instead.

## Carry on

Switch the printer on. About ten seconds after Klipper is ready, a message
offers to carry on. Choose **Carry on**, or run `RECOVER_PRINT` in the
console.

The bed heats, then the nozzle, which may be stuck to the part. The nozzle
lifts 10 mm above the tallest printed part, X and Y home, the right head is
picked up and purges at the chute, and the print goes on.

Homing Z needs an empty bed, so the printer uses the height it saved. Do not
move the bed by hand while the printer is off.

## Adjust the height

Choose **Adjust height** instead (`RECOVER_PRINT ADJUST=1`) if the bed has
moved. The printer also does this by itself when it is not certain of the
height: the power went while the print was paused, during an earlier recovery,
or during or just after a tool change or a drop to a lower height.

If the printer cannot write its record (a failing or read-only data
partition), it stops the print rather than move with a wrong record.

A power cut during a Z-hop can leave the print a fraction of a millimetre
above the part. Use **Adjust height** if the first moves print in the air.

1. The nozzle stops about 5 mm above the last printed point. Wipe any filament
   off it. It is at 150 °C.
2. Lower it with the buttons, 1 mm and then 0.1 mm at a time, until it **just
   touches the part**. The console command is `RECOVER_PRINT_MOVE Z=-0.1`.
3. Choose **It touches: carry on**, or run `RECOVER_PRINT_RESUME`.

A few seconds of the print are printed twice, which can leave a mark on that
layer.

To give up, choose **Forget it** or **Cancel**, or run `RECOVER_PRINT_DISCARD`.
Starting another print also forgets the old one.

## If it refuses

| Message | What to do |
|---|---|
| `There is no interrupted print to recover` | The print had ended, was cancelled, or had not started extruding |
| `... has changed since it was printed` | The file was uploaded again. Only the same file can be carried on |
| `Cannot tell which head is mounted` | The power went during a tool change. Seat the heads by hand, then run `RECOVER_PRINT` again |
| `The nozzle is no longer over the point the print stopped at` | X or Y was moved. Run `RECOVER_PRINT` again |

## Turn it off

The printer writes a small record, usually under 10 KB, every 5 seconds and
at every new layer while it prints. To stop that, add this to the end of `printer.cfg`:

```ini
[ff_recovery]
enabled: False
```
