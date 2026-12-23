# After a power cut

If the power goes, or Klipper shuts down, in the middle of a print, Reforge can
carry on from about where it stopped. **This has not been tried on a real
printer yet.** Stay beside the printer the first time.

Leave the part on the bed. If it has come loose, start the print again instead.

## Carry on

1. Switch the printer on. About ten seconds after Klipper is ready, a message
   offers to carry on. Choose **Carry on**, or run `RECOVER_PRINT` in the
   console.
2. The bed heats, then the nozzle, which may be stuck to the part. The nozzle
   lifts 10 mm above the tallest printed part, X and Y home, and the right head is picked up. It stops about
   5 mm above the last printed point.
3. Wipe any filament off the nozzle. It is at 150 °C.
4. Lower the nozzle with the buttons, 1 mm and then 0.1 mm at a time, until it
   **just touches the part**. The console command is
   `RECOVER_PRINT_MOVE Z=-0.1`.
5. Choose **It touches: carry on**, or run `RECOVER_PRINT_RESUME`. The head
   purges at the chute and the print goes on.

The printer needs you for step 4 because it cannot find the height by itself:
homing Z needs an empty bed, and the bed may have moved while the power was off.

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
