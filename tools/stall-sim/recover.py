#!/usr/bin/env python3
"""Kill klippy in the middle of a print, as a power cut does, and recover the
print with [ff_recovery] against a real-time MCU.

    work/creator5-sim/venv/bin/python3.12 tools/stall-sim/recover.py [CASE...]

    cut         SIGKILL while printing, start again, recover, print to the end
    shutdown    an emergency stop (M112) and FIRMWARE_RESTART instead
    macro       the same as cut, in a file that prints through a macro
    layers      the same as cut, recording nothing but the first line and
                every new layer
    cancelled   control: a cancelled print leaves nothing to recover

The cases run side by side, all of them by default. Every one prints what it
measured and exits nonzero on a failure. Needs what run.py needs, and writes
under work/stall-sim/ as it does. The printer here has one head; the tool
changes of a recovery are creator5-sim's.
"""
import argparse, json, os, shutil, subprocess, sys, time

import restart
import run

CONFIG = '''
[mcu]
serial: {work}/mcu.tty
restart_method: command

[printer]
kinematics: cartesian
max_velocity: 500
max_accel: 10000
max_z_velocity: 20
max_z_accel: 500

[force_move]
enable_force_move: True
[homing_override]
axes: xy
gcode:
    SET_KINEMATIC_POSITION X=0 Y=0 SET_HOMED=XY
[virtual_sdcard]
path: {work}
[pause_resume]
[exclude_object]
[gcode_arcs]
[ff_print]
before_macro: BEFORE
after_macro: AFTER
[gcode_macro BEFORE]
gcode:
    SET_KINEMATIC_POSITION X=0 Y=0 Z=5
[gcode_macro AFTER]
gcode:
    { action_respond_info("AFTER ran") }
[gcode_macro ZIGZAG]
gcode:
    G1 X51 E.01 F9000
    G1 X50 E.01
[ff_recovery]
path: {work}/recovery
interval: 2
[heater_bed]
heater_pin: gpio20
sensor_type: Generic 3950
sensor_pin: analog0
control: watermark
min_temp: 0
max_temp: 130
[verify_heater heater_bed]
max_error: 1000000
check_gain_time: 10000
[verify_heater extruder]
max_error: 1000000
check_gain_time: 10000
[fan_generic fanM106]
pin: gpio21
[extruder]
step_pin: gpio10
dir_pin: gpio11
heater_pin: gpio12
sensor_type: Generic 3950
sensor_pin: analog1
control: watermark
min_temp: 0
max_temp: 300
min_extrude_temp: 0
microsteps: 1
rotation_distance: 1000000
nozzle_diameter: 0.4
filament_diameter: 1.75
''' + ''.join('''[stepper_%s]
step_pin: gpio%d
dir_pin: gpio%d
endstop_pin: ^!gpio%d
microsteps: 1
rotation_distance: 1000000
position_endstop: 0
position_min: -10
position_max: 260
homing_retract_dist: 0
''' % (axis, 3 * i, 3 * i + 1, 3 * i + 2) for i, axis in enumerate('xyz'))

# The steppers above hardly step, and homing is a stand-in: nothing here is
# measured in steps.
LAYERS, LINES = 6, 40


def gcode(macro):
    """Layers of zigzag at 30 mm/s, about 4 s each, the bed at 20 C (the
    stubbed sensors read 25). E is relative and every line has its own Y."""
    out = ['M83', 'M140 S20', 'M104 S20', 'SET_FAN_SPEED FAN=fanM106 SPEED=0.5',
           'EXCLUDE_OBJECT_DEFINE NAME=PART CENTER=60,60'
           ' POLYGON=[[40,40],[90,40],[90,90],[40,90]]',
           'EXCLUDE_OBJECT_START NAME=PART']
    for layer in range(1, LAYERS + 1):
        out += ['SET_PRINT_STATS_INFO TOTAL_LAYER=%d CURRENT_LAYER=%d'
                % (LAYERS, layer),
                'G1 Z%.1f F600' % (layer * .2 + 2), 'G1 X50 Y50 F6000',
                'G1 Z%.1f F600' % (layer * .2), 'G1 F1800']
        for i in range(LINES):
            out.append('G1 X%d Y%.2f E.05 ; line %d'
                       % (50 + i % 2 * 3, 50 + i * .5, i))
            if macro:
                out.append('ZIGZAG')
    return '\n'.join(out + ['EXCLUDE_OBJECT_END NAME=PART', ''])


class Printer(restart.Printer):
    def configure(self):
        with open(self.path('printer.cfg'), 'w') as f:
            config = CONFIG.replace('{work}', self.work)
            if self.work.endswith('layers'):
                config = config.replace('interval: 2', 'interval: 600')
            f.write(config)
        with open(self.path('job.gcode'), 'w') as f:
            f.write(gcode(self.work.endswith('macro')))
        self.record = self.path('recovery/print.json')
        if os.path.exists(self.record):
            os.unlink(self.record)

    def ask(self, method, **params):
        api = run.Api(self.uds)
        reply = api.wait(api.send(method, **params), 30)
        if 'error' in reply:
            raise restart.Failed('%s: %s' % (params, reply['error']['message']))
        return reply['result']

    def gcode(self, script):
        return self.ask('gcode/script', script=script)

    def query(self, **objects):
        return self.ask('objects/query', objects=objects)['status']

    def until(self, what, check, timeout=30):
        start = time.time()
        while not check():
            if time.time() - start > timeout:
                raise restart.Failed('%s: not within %d s' % (what, timeout))
            time.sleep(.1)

    def job_state(self):
        return self.query(print_stats=['state'])['print_stats']['state']


def expect(what, ok):
    if not ok:
        raise restart.Failed(what)


def lenient_mcu(tree):
    """The MCU without its shutdown for timers over 100 ms late. It is a Linux
    process, which a busy host delays that much by itself; run.py's own MCU
    keeps the check, since lateness is what it measures."""
    source = os.path.join(run.WORK, 'lenient-mcu')
    elf = os.path.join(source, 'out', 'klipper.elf')
    stepper = os.path.join(tree, 'src', 'stepper.c')
    if (not os.path.exists(elf)
            or os.path.getmtime(elf) < os.path.getmtime(stepper)):
        shutil.rmtree(source, ignore_errors=True)
        shutil.copytree(tree, source, symlinks=True,
                        ignore=shutil.ignore_patterns('out', '__pycache__'))
        timer = os.path.join(source, 'src', 'linux', 'timer.c')
        with open(timer) as f:
            text = f.read()
        assert text.count('timer_from_us(100000)') == 1
        with open(timer, 'w') as f:
            f.write(text.replace('timer_from_us(100000)',
                                 'timer_from_us(3000000)'))
        subprocess.run(['make', '-j8'], cwd=source, check=True,
                       stdout=subprocess.DEVNULL)
    return elf


def play(case, tree, elf):
    p = Printer('recover-' + case, tree, elf)
    try:
        p.wait('ready', 0, 30)
        p.gcode('SDCARD_PRINT_FILE FILENAME=job.gcode')
        p.until('a record', lambda: os.path.exists(p.record))
        # More than two layers, for 'layers'.
        time.sleep(9 if case == 'layers' else 3)
        if case == 'cancelled':
            p.gcode('CANCEL_PRINT')
            time.sleep(3)
            expect('the record outlived the cancel',
                   not os.path.exists(p.record))
            return 'no record left'
        last = p.query(motion_report=['live_position'],
                       virtual_sdcard=['file_position'])
        starts = p.starts()
        if case == 'shutdown':
            p.gcode('M112')
            time.sleep(1)
            run.Api(p.uds).send('gcode/script', script='FIRMWARE_RESTART')
        else:
            p.host.kill()
            p.host.wait()
            p.start()
        p.wait('ready', starts, 30)

        with open(p.record) as f:
            record = json.load(f)
        with open(p.path('job.gcode')) as f:
            text = f.read()
        before = text[:record['position']]
        expect('the record is not the end of its line',
               before.endswith(record['line'] + '\n')
               and '; line' in record['line'])
        # Filament says how far each is: every line extrudes the same.
        live = last['motion_report']['live_position']
        saved = record['machine']
        lost = (live[3] - saved[3]) / (.07 if case == 'macro' else .05)
        ahead = last['virtual_sdcard']['file_position'] - record['position']
        expect('the record is ahead of the nozzle: %.1f lines' % lost,
               lost > -8 if case == 'shutdown' else lost > -1)
        expect('the record is stale: %.1f lines' % lost, lost < 60)
        expect('the file was not read ahead, so nothing was shown', ahead > 0)

        p.gcode('RECOVER_PRINT ADJUST=1')
        try:
            p.gcode('RESUME')
        except restart.Failed:
            pass
        expect('RESUME ran before the height was confirmed',
               p.job_state() == 'standby')
        # Say the bed sank 1.3 mm: the touch is that much lower.
        p.gcode('RECOVER_PRINT_MOVE Z=-5')
        p.gcode('RECOVER_PRINT_MOVE Z=-1.3')
        head = p.query(toolhead=['position'])['toolhead']['position']
        expect('the nozzle is at %s, not over %s' % (head[:3], saved[:3]),
               all(abs(a - b) < .01 for a, b in
                   zip(head, [saved[0], saved[1], saved[2] - 1.3])))
        p.gcode('RECOVER_PRINT_RESUME')
        status = p.query(exclude_object=None, print_stats=None,
                         fan_generic=None, **{'fan_generic fanM106': None})
        expect('the object is lost', status['exclude_object']['current_object']
               == 'PART')
        expect('the layer is lost', (status['print_stats']['info']
                                     ['current_layer'] or 0) >= 1)
        expect('the fan is off', status['fan_generic fanM106']['speed'] == .5)
        p.until('the rest of the print', lambda: p.job_state() == 'complete',
                45)
        end = p.query(gcode_move=['gcode_position'])['gcode_move'][
            'gcode_position']
        expect('the print ended at %s' % end[:3],
               abs(end[2] - LAYERS * .2) < 1e-6)
        p.until('the end macro', lambda: 'AFTER ran' in
                open(p.log, errors='replace').read())
        p.until('the record to go', lambda: not os.path.exists(p.record))
        return ('%.1f lines printed twice, file read %d bytes ahead'
                % (lost, ahead))
    finally:
        p.close()


CASES = ['cut', 'shutdown', 'macro', 'layers', 'cancelled']


def main():
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    p.add_argument('cases', nargs='*', metavar='CASE')
    a = p.parse_args()
    if set(a.cases) - set(CASES):
        p.error('the cases are ' + ', '.join(CASES))
    os.makedirs(run.WORK, exist_ok=True)
    tree, _ = run.build()
    elf = lenient_mcu(tree)
    sys.exit(restart.play_all(a.cases or CASES, play, tree, elf))


if __name__ == '__main__':
    main()
