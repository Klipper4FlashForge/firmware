#!/usr/bin/env python3
"""Run real klippy against a real-time MCU on a CPU budget the size of the
printer's, start a print, and see what stalls the host.

    work/creator5-sim/venv/bin/python3.12 tools/stall-sim/run.py --size-mb 32
    work/creator5-sim/venv/bin/python3.12 tools/stall-sim/run.py --cancel-after 15

klippy is the pinned fork plus our extras. The MCU is Klipper's linux MCU with
GPIO and ADC stubbed out, so its scheduler and deadlines run against the real
clock. Only klippy is throttled: on the printer the MCUs are separate chips.
Needs the klipper tree creator5-sim extracts, gcc and make. Exits nonzero if
klippy does not survive the print start. Everything is written under work/stall-sim/.
"""
import argparse, json, os, re, shutil, signal, socket, subprocess, sys
import threading, time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# The same choice of tree as tools/creator5-sim/setup.py.
VFA = os.environ.get('VFA_MODE') and '-' + os.environ['VFA_MODE'] or ''
WORK = os.path.join(ROOT, 'work', 'stall-sim' + VFA)
OVERLAY = os.path.join(ROOT, 'pkgs', 'klipper', 'payload', 'klipper', 'klippy')
# Host over printer on real move lines: tools/gcode-bench/bench_throughput.py
# here, against the figure in docs/notes/52-exclude-object-stall.md.
SLOWDOWN = 36.6
MCU_HZ = 600000000

GPIO_STUB = r'''
#include "gpio.h"
#include "internal.h"
#include "command.h"
#include "sched.h"
DECL_ENUMERATION_RANGE("pin", "gpio0", GPIO(0, 0), MAX_GPIO_LINES);
struct gpio_line { int state; };
static struct gpio_line lines[9 * MAX_GPIO_LINES];
struct gpio_out gpio_out_setup(uint32_t pin, uint8_t val)
{ struct gpio_out g = { .line = &lines[pin] }; g.line->state = !!val; return g; }
void gpio_out_reset(struct gpio_out g, uint8_t val) { g.line->state = !!val; }
void gpio_out_write(struct gpio_out g, uint8_t val) { g.line->state = !!val; }
void gpio_out_toggle_noirq(struct gpio_out g) { g.line->state ^= 1; }
void gpio_out_toggle(struct gpio_out g) { g.line->state ^= 1; }
struct gpio_in gpio_in_setup(uint32_t pin, int8_t pull_up)
{ struct gpio_in g = { .line = &lines[pin] }; return g; }
void gpio_in_reset(struct gpio_in g, int8_t pull_up) { }
uint8_t gpio_in_read(struct gpio_in g) { return 0; }
/* The fork's klippy asks every MCU for this; only FlashForge firmware has it. */
void command_get_mcu_version(uint32_t *args)
{ sendf("mcu_version year=%u date=%u version=%u", 0, 0, 0); }
DECL_COMMAND_FLAGS(command_get_mcu_version, HF_IN_SHUTDOWN, "get_mcu_version");
'''

ADC_STUB = r'''
#include "gpio.h"
#include "command.h"
#include "sched.h"
DECL_CONSTANT("ADC_MAX", 4095);
#define ANALOG_START (1<<12)
DECL_ENUMERATION_RANGE("pin", "analog0", ANALOG_START, 8);
struct gpio_adc gpio_adc_setup(uint32_t pin) { return (struct gpio_adc){ .fd = 0 }; }
uint32_t gpio_adc_sample(struct gpio_adc g) { return 0; }
uint16_t gpio_adc_read(struct gpio_adc g) { return 3911; } /* about 25C */
void gpio_adc_cancel_sample(struct gpio_adc g) { }
'''

PARSE_TIMER = '''

_untimed_parse = _parse_metadata
def _parse_metadata(path):
    import os, time
    wall, cpu = time.monotonic(), time.process_time()
    time.sleep(float(os.environ.get('STALLSIM_BLOCK', 0)))
    result = _untimed_parse(path)
    logging.info("stallsim: parse took %.2f s, %.3f s of CPU",
                 time.monotonic() - wall, time.process_time() - cpu)
    return result
'''

FAN_COUNTER = '''

_uncounted_request = GCodeRequestQueue.queue_gcode_request
def _queue_gcode_request(self, value):
    logging.info("stallsim: fan update queued")
    _uncounted_request(self, value)
GCodeRequestQueue.queue_gcode_request = _queue_gcode_request
'''

NO_FAN_HOLD = '''

ExcludeObject._hold_while_skipping = lambda self, fan: None
'''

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

[manual_stepper probe]
step_pin: gpio3
dir_pin: gpio4
enable_pin: gpio5
microsteps: 16
rotation_distance: 40
velocity: 10

[heater_bed]
heater_pin: gpio1
sensor_type: Generic 3950
sensor_pin: analog0
control: watermark
min_temp: 0
max_temp: 130

[verify_heater heater_bed]
max_error: 1000000
check_gain_time: 10000

[idle_timeout]
timeout: 3600

[ff_print]

[exclude_object]

# The printer drives its part fan this way: M106 is a macro over fan_generic.
[fan_generic fanM106]
pin: gpio6

[gcode_macro M106]
gcode:
    SET_FAN_SPEED FAN=fanM106 SPEED={{ params.S|default(255)|float / 255.0 }}

[extruder]
step_pin: gpio10
dir_pin: gpio11
enable_pin: gpio12
microsteps: 16
rotation_distance: 8
nozzle_diameter: 0.4
filament_diameter: 1.75
heater_pin: gpio13
sensor_type: Generic 3950
sensor_pin: analog1
control: watermark
min_temp: 0
max_temp: 300
min_extrude_temp: 0

[gcode_macro FF_BEFORE_PRINT_START]
gcode:
    M118 before-print-start {{ rawparams }}
    M140 S60
    # Motion straight after the parse, as the real print start homes.
    MANUAL_STEPPER STEPPER=probe ENABLE=1 SET_POSITION=0
    {{% for i in range(1, 21) %}}
    MANUAL_STEPPER STEPPER=probe MOVE={{ i % 2 * 5 }}
    {{% endfor %}}

[gcode_macro FF_AFTER_PRINT_END]
gcode:
    M118 after-print-end
'''


def patch_clock(tree):
    """Give the MCU the mainboard's 600 MHz, whose 32-bit clock wraps every
    7.16 s: a host that stays silent longer than that loses a wrap. 600 MHz is
    not a whole number of ticks per nanosecond, so the conversions change too."""
    def sub(path, old, new):
        with open(path) as f:
            text = f.read()
        assert old in text, (path, old)
        with open(path, 'w') as f:
            f.write(text.replace(old, new))
    linux = os.path.join(tree, 'src', 'linux')
    sub(os.path.join(linux, 'Kconfig'), 'default 50000000',
        'default %d' % MCU_HZ)
    timer = os.path.join(linux, 'timer.c')
    sub(timer, 'ts.tv_nsec / NSECS_PER_TICK',
        '(uint64_t)ts.tv_nsec * (CONFIG_CLOCK_FREQ / 1000000) / 1000')
    sub(timer, 'counter_diff * NSECS_PER_TICK',
        '(int64_t)counter_diff * 1000 / (CONFIG_CLOCK_FREQ / 1000000)')
    sub(timer, 'if ((unsigned long)ts.tv_nsec >= NSECS) {',
        'while ((unsigned long)ts.tv_nsec >= NSECS) {')


def tolerate_late_steps(tree):
    """Let the MCU take a step up to 100 ms late, as far as its Linux timers
    may be. On a printer 1 ms late means a chip out of cycles; here it means a
    busy host descheduled the MCU process, whatever klippy did. A command that
    klippy sends too late still shuts the MCU down."""
    stepper = os.path.join(tree, 'src', 'stepper.c')
    with open(stepper) as f:
        text = f.read()
    if '-timer_from_us(100000)' in text:
        return
    assert text.count('-timer_from_us(1000)') == 1
    with open(stepper, 'w') as f:
        f.write(text.replace('-timer_from_us(1000)', '-timer_from_us(100000)'))


def share_clock(tree):
    """Time klippy by the clock the linux MCU reads. A real host and MCU differ
    by parts per million; the two monotonic clocks of one machine need not (10%
    apart under WSL2), which the MCU would be charged with."""
    klippy = os.path.join(tree, 'klippy')
    helper = os.path.join(klippy, 'chelper', 'pyhelper.c')
    with open(helper) as f:
        text = f.read()
    if 'CLOCK_MONOTONIC_RAW' not in text:
        return
    with open(helper, 'w') as f:
        f.write(text.replace('CLOCK_MONOTONIC_RAW', 'CLOCK_MONOTONIC'))
    # The fork builds its helper with the MIPS cross compiler.
    subprocess.run([sys.executable, '-c', 'import chelper;'
                    'chelper.GCC_CMD = "gcc"; chelper.get_ffi()'],
                   cwd=klippy, check=True)


def build(hold_fans=True):
    """A copy of the pinned klippy with our extras, and its linux MCU."""
    base = os.path.join(ROOT, 'work', 'creator5-sim' + VFA)
    version = re.search(r'^KLIPPER_VERSION="(\w+)"',
                        open(os.path.join(ROOT, 'versions.env')).read(), re.M)[1]
    src = os.path.join(base, 'klipper-' + version)
    if not os.path.isdir(src):
        sys.exit('no %s -- run tools/creator5-sim/run.py once first' % src)
    tree = os.path.join(WORK, 'klipper-' + version)
    if not os.path.isdir(tree):
        shutil.copytree(src, tree, symlinks=True,
                        ignore=shutil.ignore_patterns('out', '.config*'))
        for name, text in (('gpio.c', GPIO_STUB), ('analog.c', ADC_STUB)):
            with open(os.path.join(tree, 'src', 'linux', name), 'w') as f:
                f.write(text)
        shutil.copy(os.path.join(tree, 'test', 'configs', 'linuxprocess.config'),
                    os.path.join(tree, '.config'))
        patch_clock(tree)
    # The files our patches change, in a tree that is reused between runs.
    for name in ('klippy.py', 'toolhead.py'):
        shutil.copy(os.path.join(src, 'klippy', name),
                    os.path.join(tree, 'klippy', name))
    shutil.copytree(OVERLAY, os.path.join(tree, 'klippy'), dirs_exist_ok=True)
    share_clock(tree)
    tolerate_late_steps(tree)
    # Harness-only: every fan change that goes on its way to the MCU.
    with open(os.path.join(tree, 'klippy', 'extras', 'output_pin.py'),
              'r+') as f:
        if FAN_COUNTER not in f.read():
            f.write(FAN_COUNTER)
    if not hold_fans:
        with open(os.path.join(tree, 'klippy', 'extras',
                               'exclude_object.py'), 'a') as f:
            f.write(NO_FAN_HOLD)
    # Harness-only, in the copy: how long the print-start parse itself takes.
    with open(os.path.join(tree, 'klippy', 'extras', 'ff_print.py'), 'a') as f:
        f.write(PARSE_TIMER)
    elf = os.path.join(tree, 'out', 'klipper.elf')
    stepper = os.path.join(tree, 'src', 'stepper.c')
    if (not os.path.exists(elf)
            or os.path.getmtime(elf) < os.path.getmtime(stepper)):
        for target in (['olddefconfig'], []):
            subprocess.run(['make', '-j8'] + target, cwd=tree, check=True,
                           stdout=subprocess.DEVNULL)
    return tree, elf


def make_gcode(path, size_mb, tower_keys=True, tower=False):
    """An Orca-shaped file: the config block at the end names wipe_tower_x/y,
    and nothing in the body marks a tower."""
    with open(path, 'w') as f:
        f.write('M140 S60\nT0\n;HEIGHT:0.2\nG90\n')
        block = ''.join('G1 X%.3f Y%.3f F6000\n' % (10 + i % 200 * .5,
                                                   10 + i % 170 * .5)
                        for i in range(2000))
        while f.tell() < size_mb * 1000000:
            f.write(block)
        f.write('; enable_prime_tower = %d\n; wipe_tower_x = 165\n' % tower +
                '; wipe_tower_y = 250\n; prime_tower_width = 35\n'
                if tower_keys else '; enable_prime_tower = 0\n')


def make_object_gcode(path, lines, fan_every):
    """One object holding the whole plate, as a sliced single part is, with the
    fan changes inside it that cooling makes."""
    with open(path, 'w') as f:
        f.write('EXCLUDE_OBJECT_DEFINE NAME=PART CENTER=60,60'
                ' POLYGON=[[10,10],[110,10],[110,110],[10,110]]\n'
                'G90\nM83\nEXCLUDE_OBJECT_START NAME=PART\n')
        for i in range(lines):
            f.write('G1 X%d Y%d E0.05 F3000\n'
                    % (10 + i % 2 * 5, 10 + i // 2 % 20))
            if fan_every and i % fan_every == 0:
                f.write('M106 S%d\n' % (128 + i // fan_every % 2 * 127))
        f.write('EXCLUDE_OBJECT_END NAME=PART\n')


class Api:
    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect(path)
        self.buf, self.next_id = b'', 0

    def send(self, method, **params):
        self.next_id += 1
        self.sock.sendall(json.dumps({'id': self.next_id, 'method': method,
                                      'params': params}).encode() + b'\x03')
        return self.next_id

    def wait(self, ident, timeout):
        self.sock.settimeout(timeout)
        while True:
            while b'\x03' in self.buf:
                msg, self.buf = self.buf.split(b'\x03', 1)
                msg = json.loads(msg)
                if msg.get('id') == ident:
                    return msg
            data = self.sock.recv(65536)
            if not data:
                raise OSError('klippy closed the API socket')
            self.buf += data


class Throttle(threading.Thread):
    """Let a process run for a fraction of every slice of wall time, by
    stopping and continuing it. No root and no cgroup delegation needed."""
    RUN = .001

    def __init__(self, pid, share):
        super().__init__(daemon=True)
        self.pid, self.share = pid, share
        self.done = threading.Event()

    def run(self):
        try:
            while not self.done.is_set():
                os.kill(self.pid, signal.SIGSTOP)
                time.sleep(self.RUN * (1 - self.share) / self.share)
                os.kill(self.pid, signal.SIGCONT)
                time.sleep(self.RUN)
        except ProcessLookupError:
            pass

    def stop(self):
        self.done.set()
        self.join()
        try:
            os.kill(self.pid, signal.SIGCONT)
        except ProcessLookupError:
            pass


def cpu_seconds(pid):
    fields = open('/proc/%d/stat' % pid).read().rsplit(')', 1)[1].split()
    return (int(fields[11]) + int(fields[12])) / os.sysconf('SC_CLK_TCK')


def main():
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    p.add_argument('--size-mb', type=float, default=32)
    p.add_argument('--no-tower-keys', action='store_true',
                   help='control: leave wipe_tower_x/y out of the file')
    p.add_argument('--tower', action='store_true',
                   help='say the prime tower is enabled')
    p.add_argument('--block', type=float, default=0,
                   help='control: also block the reactor this long in the parse')
    p.add_argument('--cancel-after', type=float,
                   help='print one object instead and cancel it this many'
                        ' seconds in')
    p.add_argument('--fan-every', type=int, default=50,
                   help='with --cancel-after: a fan change every N moves')
    p.add_argument('--no-fan-hold', action='store_true',
                   help='control: with --cancel-after, send every fan change'
                        ' of the cancelled object')
    p.add_argument('--gcode', help='print this file instead of a generated one')
    p.add_argument('--cpu', type=float, default=100 / SLOWDOWN,
                   help='klippy CPU quota, percent of one host core')
    p.add_argument('--watch', type=float, default=30,
                   help='seconds to watch after the print is started; with'
                        ' --cancel-after, the most to wait for the end of the'
                        ' file')
    a = p.parse_args()

    os.makedirs(WORK, exist_ok=True)
    tree, elf = build(not a.no_fan_hold)
    name = 'print.gcode'
    if a.cancel_after is not None:
        make_object_gcode(os.path.join(WORK, name), 100000, a.fan_every)
    elif a.gcode:
        shutil.copy(a.gcode, os.path.join(WORK, name))
    else:
        make_gcode(os.path.join(WORK, name), a.size_mb,
                   not a.no_tower_keys, a.tower)
    with open(os.path.join(WORK, 'printer.cfg'), 'w') as f:
        f.write(CONFIG.format(work=WORK))
    log, uds = os.path.join(WORK, 'klippy.log'), os.path.join(WORK, 'uds')
    for path in (log, uds):
        if os.path.exists(path):
            os.unlink(path)

    os.environ['STALLSIM_BLOCK'] = str(a.block)
    mcu = subprocess.Popen([elf, '-I', os.path.join(WORK, 'mcu.tty')])
    host = throttle = None
    try:
        time.sleep(.5)
        host = subprocess.Popen(
            ['taskset', '-c', '0', sys.executable,
             os.path.join(tree, 'klippy', 'klippy.py'),
             os.path.join(WORK, 'printer.cfg'), '-l', log, '-a', uds])
        deadline = time.time() + 90
        while True:
            if os.path.exists(uds):
                api = Api(uds)
                state = api.wait(api.send('info'), 30)['result']['state']
                if state == 'ready':
                    break
            if time.time() > deadline or host.poll() is not None:
                sys.exit('klippy did not become ready, see %s' % log)
            time.sleep(.5)

        # The bed is hot before the print, as after a preheat.
        api.wait(api.send('gcode/script', script='M140 S60'), 30)
        throttle = Throttle(host.pid, a.cpu / 100)
        throttle.start()
        before = cpu_seconds(host.pid), time.time()
        time.sleep(5)
        used = (cpu_seconds(host.pid) - before[0]) / (time.time() - before[1])
        print('klippy idle now uses %.1f%% of a core' % (used * 100))
        print('klippy at %.1f%% of a host core, bed heating' % a.cpu)

        api.send('gcode/script', script='SDCARD_PRINT_FILE FILENAME=' + name)
        start = time.time()
        probe, worst, shutdown = Api(uds), 0., None
        cancel_at = a.cancel_after
        while time.time() - start < a.watch and shutdown is None:
            sent = time.time()
            try:
                info = probe.wait(probe.send('info'), a.watch)['result']
            except OSError as e:
                shutdown = str(e)
                break
            worst = max(worst, time.time() - sent)
            if cancel_at is not None and time.time() - start > cancel_at:
                api.send('gcode/script', script='EXCLUDE_OBJECT NAME=PART')
                cancel_at = None
            if info['state'] != 'ready':
                shutdown = info['state_message']
            if a.cancel_after is not None and cancel_at is None:
                with open(log, errors='replace') as f:
                    if 'Finished SD card print' in f.read():
                        break
            time.sleep(.1)
        print('longest the reactor did not answer: %.2f s' % worst)
        print('result: %s' % (
            shutdown or 'still ready after %.0f s' % (time.time() - start)))
    finally:
        if throttle:
            throttle.stop()
        if host:
            host.kill()
            host.wait()
        mcu.kill()
        mcu.wait()
    if a.cancel_after is not None:
        text = open(log, errors='replace').read()
        after = text.partition('Excluding object PART')[2]
        print('fan updates queued after the cancel: %d'
              % after.count('stallsim: fan update queued'))
        print('file read to the end: %s'
              % ('yes' if 'Finished SD card print' in after else 'no'))
    seen = set()
    for line in open(log, errors='replace'):
        kind = line[:20]
        if kind in seen:
            continue
        seen.add(kind)
        if re.search(r'stallsim: parse|ff_print:|Resetting prediction|Timer too close|Lost communication|'
                     r'Transition to shutdown|Missed scheduling|Traceback', line):
            print('  log: ' + line.rstrip()[:200])
    if shutdown:
        sys.exit(1)


if __name__ == "__main__":
    main()
