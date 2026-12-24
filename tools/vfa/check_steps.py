#!/usr/bin/env python3
"""Does [wall_waves] in the pinned Klipper move the motors as it should?

    VFA_MODE=flash bin/fetch-assets.sh; bin/build-mainboard.sh    (or make build)
    VFA_MODE=noflash work/creator5-sim/venv/bin/python tools/creator5-sim/setup.py
    work/creator5-sim/venv/bin/python tools/vfa/check_steps.py

Klipper runs the same moves twice into a file, without and with a made-up
model, input shaper on, with the shipped steppers and motor sections and the
dictionary of a real mainboard firmware. The steps of both runs
are turned back into motor positions. Their difference has to be the wave the
model asks for, and no step pair may come closer than the mainboard stands.
"""
import configparser, json, math, re, subprocess, sys, tempfile
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
SIM = ROOT / 'work/creator5-sim-noflash'
DICT = ROOT / 'work/mainboard/klipper.dict'
FREQ = 600e6                    # the mainboard's clock
WAVE, SIZE = 2., 5.             # mm of belt per wave, um
GCODE = """SET_KINEMATIC_POSITION X=50 Y=50 Z=10
G1 X200 F6000
G1 Y200 F6000
G1 X60 Y60 F12000
G1 X61 F600
G4 P500
G1 X180 F3000
SET_INPUT_SHAPER SHAPER_FREQ_X=55
G1 Y150 F9000
SET_WALL_WAVES ENABLE=0
SET_WALL_WAVES ENABLE=1
G1 X60 F6000
G4 P3000
M400
G4 P3000
M400
"""


def shipped():
    base = configparser.RawConfigParser(strict=False, inline_comment_prefixes=('#', ';'))
    base.read(ROOT / 'pkgs/klipper-config/payload/config/printer.base.cfg')
    return base


def config(extra):
    """The shipped motion hardware, as far as it hangs on the mainboard"""
    base = shipped()
    # Endstops on the other boards, on free pins of this one
    base.set('stepper_y', 'endstop_pin', 'PA14')
    base.set('stepper_z', 'endstop_pin', 'PA13')
    base.set('stepper_z', 'position_endstop', '0')
    for pin, name in ((8, 'step'), (9, 'dir'), (10, 'enable')):
        base.set('stepper_z', name + '_pin', '%sPJ%d' % ('!' * (name == 'enable'), pin))
    out = ['[mcu]\nserial: /dev/null\n[printer]'] + ['%s: %s' % (k, base.get('printer', k)) for k in (
        'kinematics', 'max_velocity', 'max_accel', 'max_z_velocity', 'max_z_accel')]
    for axis in 'xyz':
        for section in ('stepper_' + axis, 'mclib stepper_' + axis):
            out += ['[%s]' % section] + ['%s: %s' % i for i in base.items(section)]
    out.append('[force_move]\nenable_force_move: True\n[input_shaper]\n'
               'shaper_freq_x: 60\nshaper_freq_y: 45\nshaper_type: mzv\n' + extra)
    return '\n'.join(out) + '\n'


def run(tree, folder, name, extra, gcode=GCODE):
    (folder / 'in.gcode').write_text(gcode)
    (folder / (name + '.cfg')).write_text(config(extra))
    dic = DICT
    done = subprocess.run([sys.executable, ROOT / 'tools/creator5-sim/host.py', tree, folder / (name + '.cfg'),
                           '-i', folder / 'in.gcode', '-o', folder / name, '-d', dic],
                          capture_output=True, text=True, timeout=50)
    if done.returncode or not (folder / name).exists():
        sys.exit('klippy failed:\n' + (done.stdout + done.stderr)[-3000:])
    text = subprocess.run([sys.executable, tree / 'klippy/parsedump.py', dic, folder / name],
                          capture_output=True, text=True, check=True).stdout
    return steps(text)


def steps(text):
    """{oid: (times, positions)} of every stepper"""
    state, out = {}, {}
    for line in text.splitlines():
        m = re.match(r'(\w+) (.*)', line.strip())
        if not m or m[1] not in ('queue_step', 'set_next_step_dir', 'reset_step_clock'):
            continue
        p = dict((k, int(v)) for k, v in re.findall(r'(\w+)=(-?\d+)', m[2]))
        s = state.setdefault(p['oid'], dict(clock=0, dir=1, pos=0))
        t, x = out.setdefault(p['oid'], ([], []))
        if m[1] == 'set_next_step_dir':
            s['dir'] = 1 if p['dir'] else -1
        elif m[1] == 'reset_step_clock':
            s['clock'] = p['clock']
        else:
            n, i = p['count'], np.arange(1, p['count'] + 1)
            c = s['clock'] + i * p['interval'] + p['add'] * i * (i - 1) // 2
            t.append(c)
            x.append(s['pos'] + s['dir'] * i)
            s['clock'], s['pos'] = int(c[-1]), s['pos'] + s['dir'] * n
    return {k: (np.concatenate(t) / FREQ, np.concatenate(x)) for k, (t, x) in out.items() if t}


def main():
    tree = Path((SIM / 'klipper-path').read_text())
    zero = [0.] * 3
    row = [0, WAVE] + ([SIZE] + zero) * 2 + [0.] * 8
    model = {'stepper_x': [row], 'stepper_y': [row]}
    with tempfile.TemporaryDirectory(prefix='wall-steps-') as d:
        plain, waved = (run(tree, Path(d), n, '[wall_waves]\n' + m) for n, m in (
            ('plain', ''), ('waved', 'model: ' + json.dumps(model))))
    base = shipped()
    bad = False
    for n, oid in enumerate(sorted(plain, key=lambda o: -len(plain[o][0]))[:2]):
        axis = 'stepper_x'
        dist = float(base.get(axis, 'rotation_distance')) / 200. / float(base.get(axis, 'microsteps'))
        (t0, x0), (t1, x1) = plain[oid], waved[oid]
        t = np.arange(t0[0] + .05, t0[-1] - .05, 2e-4)
        a = np.interp(t, t0, x0) * dist * 1e3
        b = np.interp(t, t1, x1) * dist * 1e3
        v = np.gradient(a, t) / 1e3
        steady = (abs(np.gradient(v, t)) < 50.) & (abs(v) > 30.) & (abs(v) < 140.)
        diff = (b - a)[steady]
        pos = a[steady] / 1e3
        k = 2. * math.pi / WAVE
        A = np.stack([np.cos(k * pos), np.sin(k * pos), np.ones(len(pos))], 1)
        c = np.linalg.lstsq(A, diff, rcond=None)[0]
        size, left = math.hypot(c[0], c[1]), float(np.std(diff - A @ c))
        end = (x1[-1] - x0[-1]) * dist * 1e3
        turns = np.flatnonzero(np.diff(np.sign(np.diff(x1))) != 0)
        gap = float(np.min(t1[turns + 2] - t1[turns + 1])) * 1e6 if len(turns) else math.inf
        gap0 = float(np.min(np.diff(t1))) * 1e6
        ok = abs(size - SIZE) < .5 and left < 1.5 and abs(end) < SIZE + 3. and gap > 90.
        bad |= not ok
        print('motor %d: wave %.2f um (asked %.2f), rest %.2f um, end off %.1f um, '
              'closest reversal %.0f us, closest steps %.1f us, %d steady points: %s'
              % (n, size, SIZE, left, end, gap, gap0, len(diff), 'ok' if ok else 'FAILED'))
    return int(bad)


if __name__ == '__main__':
    sys.exit(main())
