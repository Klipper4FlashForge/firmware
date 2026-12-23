#!/usr/bin/env python3
"""Change a pin with the toolhead idle and more file to read, on a CPU budget
the size of the printer's, and see whether the change reaches the MCU in time.

    work/creator5-sim/venv/bin/python3.12 tools/stall-sim/pin.py [CASE...]

    patched     the klippy we ship
    unpatched   control: without pkgs/klipper/pin-flush.patch

This is the end of a tool change: the moves have finished, the lock motor's
current is lowered, and the file goes on with short moves. The cases run side
by side; exits nonzero if a change is sent late or nearly so. Needs what run.py
needs, and writes under work/stall-sim/ as it does.
"""
import argparse, os, shutil, subprocess, sys, time

import recover
import restart
import run

CONFIG = '''
[mcu]
serial: {work}/mcu.tty
restart_method: command

[printer]
kinematics: none
max_velocity: 500
max_accel: 10000

[virtual_sdcard]
path: {work}

[output_pin lock]
pin: gpio6
'''
# Every block is more than the two seconds of motion klippy reads ahead.
CHANGES, MOVES = 4, 1000
# A pin change has to leave the host with this much time to spare, in seconds.
# It is planned BUFFER_TIME_START, 0.25, ahead.
SPARE = .1

# Harness-only: how long before it is due every change is sent.
SETUP = '''
import logging
import extras.output_pin as o
_set = o.PrinterOutputPin._set_pin
def _timed(self, print_time, value):
    mcu = self.mcu_pin.get_mcu()
    now = mcu.estimated_print_time(self.printer.get_reactor().monotonic())
    logging.info("stallsim: pin spare %.3f", print_time - now)
    return _set(self, print_time, value)
o.PrinterOutputPin._set_pin = _timed
'''


def gcode():
    out = []
    for i in range(CHANGES):
        out += ['M400', 'SET_PIN PIN=lock VALUE=%d' % ((i + 1) % 2)]
        out += ['G1 X%.3f Y%.3f F6000' % (10 + j * .2, 10 + j % 7 * .1)
                for j in range(MOVES)]
    return '\n'.join(out + [''])


class Printer(restart.Printer):
    def configure(self):
        with open(self.path('printer.cfg'), 'w') as f:
            f.write(CONFIG.replace('{work}', self.work))
        with open(self.path('job.gcode'), 'w') as f:
            f.write(gcode())

    def start(self):
        self.boot = self.boot[:2] + (self.boot[2] + SETUP,)
        super().start()


def unpatched(tree):
    """The same klippy without the patch, in a tree of its own."""
    target = os.path.join(run.WORK, 'pin-unpatched')
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(os.path.join(tree, 'klippy'),
                    os.path.join(target, 'klippy'), symlinks=True,
                    ignore=shutil.ignore_patterns('__pycache__'))
    subprocess.run(['patch', '-p1', '--reverse', '--force', '--silent',
                    '--input=' + os.path.join(run.ROOT, 'pkgs', 'klipper',
                                              'pin-flush.patch')],
                   cwd=target, check=True)
    return target


def play(case, tree, elf):
    p = Printer('pin-' + case, unpatched(tree) if case == 'unpatched' else tree,
                elf)
    throttle = None
    try:
        p.wait('ready', 0, 30)
        throttle = run.Throttle(p.host.pid, 1 / run.SLOWDOWN)
        throttle.start()
        run.Api(p.uds).send('gcode/script',
                            script='SDCARD_PRINT_FILE FILENAME=job.gcode')
        start = time.time()
        while time.time() - start < 60:
            with open(p.log, errors='replace') as f:
                log = f.read()
            spare = [float(line.split()[-1]) for line in log.splitlines()
                     if 'stallsim: pin spare' in line]
            told = 'sent %s ms before due' % ', '.join(
                '%.0f' % (s * 1000) for s in spare)
            if 'Timer too close' in log:
                raise restart.Failed('Timer too close; ' + told)
            if 'Finished SD card print' in log:
                if len(spare) < CHANGES or min(spare) < SPARE:
                    raise restart.Failed(told)
                return told
            time.sleep(.2)
        raise restart.Failed('the file did not end')
    finally:
        if throttle:
            throttle.stop()
        p.close()


CASES = ['patched', 'unpatched']


def main():
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    p.add_argument('cases', nargs='*', metavar='CASE')
    a = p.parse_args()
    if set(a.cases) - set(CASES):
        p.error('the cases are ' + ', '.join(CASES))
    os.makedirs(run.WORK, exist_ok=True)
    tree, _ = run.build()
    elf = recover.lenient_mcu(tree)
    sys.exit(restart.play_all(a.cases or CASES, play, tree, elf))


if __name__ == '__main__':
    main()
