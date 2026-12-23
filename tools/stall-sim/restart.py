#!/usr/bin/env python3
"""Restart real klippy against a real-time MCU, with a level-board wake-up tool
that behaves as the printer's does when the board was not reset: it never
returns.

    work/creator5-sim/venv/bin/python3.12 tools/stall-sim/restart.py [CASE...]

    restart        RESTART on a ready printer
    changed        RESTART after a config edit that the MCU has to be reset for
    firmware       FIRMWARE_RESTART, with a tool that finds its board
    config-error   break the config, FIRMWARE_RESTART, mend it, FIRMWARE_RESTART
    unpatched      control: RESTART without pkgs/klipper/restart.patch

The cases run side by side, all of them by default. Exits nonzero if klippy
does not come back in one. Needs what run.py needs, and writes under
work/stall-sim/ as it does.
"""
import argparse, concurrent.futures, os, subprocess, sys, time

import run

CONFIG = '''
[mcu]
serial: {work}/mcu.tty
restart_method: command

[printer]
kinematics: none
max_velocity: 500
max_accel: 10000

[fan_generic fan]
pin: gpio{pin}
'''
CASES = ['restart', 'changed', 'firmware', 'config-error', 'unpatched']


class Failed(Exception):
    pass


class Printer:
    """One klippy and its MCU, in a directory of their own."""

    def __init__(self, case, tree, elf):
        self.work = os.path.join(run.WORK, 'restart-' + case)
        os.makedirs(self.work, exist_ok=True)
        self.log, self.uds = self.path('klippy.log'), self.path('uds')
        for path in (self.log, self.uds):
            if os.path.exists(path):
                os.unlink(path)
        tool = self.path('wakeup_level')
        with open(tool, 'w') as f:
            f.write('#!/bin/sh\n%s\n'
                    % ('exit 0' if case == 'firmware' else 'exec sleep 600'))
        os.chmod(tool, 0o755)
        self.configure()

        module, setup = 'klippy', 'k.Printer.LEVEL_BOARD_WAKEUP = %r' % tool
        if case == 'unpatched':
            module, setup = 'klippy_unpatched', ''
            self.unpatch(os.path.join(tree, 'klippy'), module)
        self.mcu = subprocess.Popen([elf, '-I', self.path('mcu.tty')])
        time.sleep(.5)
        self.boot = (os.path.join(tree, 'klippy'), module, setup)
        self.start()

    def start(self):
        self.host = subprocess.Popen(
            [sys.executable, '-c', 'import sys; sys.path.insert(0, %r)\n'
             'import %s as k\n%s\nk.main()'
             % self.boot,
             self.path('printer.cfg'), '-l', self.log, '-a', self.uds,
             '-I', self.path('gcode.tty')],
            start_new_session=True)

    def path(self, name):
        return os.path.join(self.work, name)

    def unpatch(self, klippy, module):
        target = os.path.join(klippy, module + '.py')
        subprocess.run(['patch', '--reverse', '--force', '--silent',
                        '--output=' + target,
                        '--input=' + os.path.join(run.ROOT, 'pkgs', 'klipper',
                                                  'restart.patch'),
                        os.path.join(klippy, 'klippy.py')], check=True)
        with open(target) as f:
            text = f.read()
        assert text.count('/usr/prog/bin && ./wakeup_level') == 1
        with open(target, 'w') as f:
            f.write(text.replace('/usr/prog/bin &&', self.work + ' &&'))

    def configure(self, pin=6, broken=False):
        with open(self.path('printer.cfg'), 'w') as f:
            f.write(CONFIG.format(work=self.work, pin=pin)
                    + ('[no_such_module]\n' if broken else ''))

    def starts(self):
        try:
            with open(self.log, errors='replace') as f:
                return f.read().count('Start printer at')
        except OSError:
            return 0

    def state(self):
        try:
            api = run.Api(self.uds)
            return api.wait(api.send('info'), 2)['result']['state']
        except (OSError, KeyError):
            return None

    def wait(self, expect, after, timeout):
        """Until a klippy started later than the first `after` says expect."""
        start = time.time()
        while self.starts() <= after or self.state() != expect:
            if time.time() - start > timeout:
                raise Failed('not %s within %.0f s' % (expect, timeout))
            time.sleep(.2)
        return time.time() - start

    def restart(self, command, expect='ready', timeout=40):
        before = self.starts()
        run.Api(self.uds).send('gcode/script', script=command)
        return '%s: %s again after %.0f s' % (
            command, expect, self.wait(expect, before, timeout))

    def close(self):
        os.killpg(self.host.pid, 9)
        self.host.wait()
        self.mcu.kill()
        self.mcu.wait()


def play(case, tree, elf):
    printer = Printer(case, tree, elf)
    try:
        printer.wait('ready', 0, 30)
        if case == 'changed':
            printer.configure(pin=7)
        if case == 'config-error':
            printer.configure(broken=True)
            first = printer.restart('FIRMWARE_RESTART', 'error')
            printer.configure()
            return first + ', ' + printer.restart('FIRMWARE_RESTART')
        return printer.restart('FIRMWARE_RESTART' if case == 'firmware'
                               else 'RESTART')
    finally:
        printer.close()


def play_all(cases, play, tree, elf):
    """Run the cases side by side; true if one failed."""
    failed = False
    with concurrent.futures.ThreadPoolExecutor() as pool:
        jobs = {case: pool.submit(play, case, tree, elf) for case in cases}
        for case, job in jobs.items():
            try:
                print('%s: ok: %s' % (case, job.result()))
            except Failed as e:
                failed = True
                print('%s: FAILED: %s' % (case, e))
    return failed


def main():
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    p.add_argument('cases', nargs='*', metavar='CASE',
                   help='one of ' + ', '.join(CASES))
    a = p.parse_args()
    if set(a.cases) - set(CASES):
        p.error('no such case: %s' % ', '.join(set(a.cases) - set(CASES)))

    os.makedirs(run.WORK, exist_ok=True)
    tree, elf = run.build()
    sys.exit(play_all(a.cases or CASES, play, tree, elf))


if __name__ == '__main__':
    main()
