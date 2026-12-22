#!/usr/bin/env python3
"""Run real klippy against a real-time MCU on a CPU budget the size of the
printer's, start a print, and see what stalls the host.

    work/creator5-sim/venv/bin/python3.12 tools/stall-sim/run.py --size-mb 32
    work/creator5-sim/venv/bin/python3.12 tools/stall-sim/run.py --cancel-after 15
    work/creator5-sim/venv/bin/python3.12 tools/stall-sim/run.py --resume toolchange

klippy is the pinned fork plus our extras. The MCU is Klipper's linux MCU with
GPIO and ADC stubbed out, so its scheduler and deadlines run against the real
clock. Only klippy's main thread is throttled: on the printer the MCUs are
separate chips, and the thread that talks to them has a second core.
Needs the klipper tree creator5-sim extracts, gcc and make. Exits nonzero if
klippy does not survive the print start. Everything is written under work/stall-sim/.
"""
import argparse, json, math, os, pathlib, re, shutil, signal, socket, subprocess, sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# Runs side by side need a directory each, and a STALLSIM_CORE each.
WORK = os.environ.get('STALLSIM_WORK', os.path.join(ROOT, 'work', 'stall-sim'))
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
    wall, cpu = time.monotonic(), time.thread_time()
    time.sleep(float(os.environ.get('STALLSIM_BLOCK', 0)))
    result = _untimed_parse(path)
    logging.info("stallsim: parse took %.2f s, %.3f s of CPU",
                 time.monotonic() - wall, time.thread_time() - cpu)
    return result
'''

FAN_COUNTER = '''

_uncounted_request = GCodeRequestQueue.queue_gcode_request
def _queue_gcode_request(self, value):
    logging.info("stallsim: fan update queued")
    _uncounted_request(self, value)
GCodeRequestQueue.queue_gcode_request = _queue_gcode_request
'''

# How far ahead of the MCU's clock the motion already sent still reaches once
# more has been worked out and sent -- and, from a standstill, how far ahead the
# first move still is by then. Below zero the MCU got steps whose time was past.
# Preloaded into klippy: holds its main thread to a share of a core by making it
# sleep whenever it has used more CPU than that. Time spent waiting is not
# charged, so an idle klippy still wakes the moment a timer is due. The thread
# that talks to the MCUs is left alone: the printer has a second core for it,
# and slowing it starves the link, which on the printer answers within 1 ms.
SLOW_C = r'''
#define _GNU_SOURCE
#include <pthread.h>
#include <signal.h>
#include <stdlib.h>
#include <time.h>
#include <unistd.h>
static pthread_t planner;
static volatile sig_atomic_t on, asleep;
static struct timespec nap;
static double read_clock(clockid_t id) {
    struct timespec t;
    clock_gettime(id, &t);
    return t.tv_sec + t.tv_nsec * 1e-9;
}
static void doze(int sig) { nanosleep(&nap, NULL); asleep = 0; }
static void toggle(int sig) { on = !on; }
static void *watch(void *arg) {
    const double burst = 50e-6, share = atof(getenv("STALLSIM_SHARE"));
    clockid_t cpu;
    pthread_getcpuclockid(planner, &cpu);
    for (;;) {
        while (!on)
            usleep(1000);
        double last = read_clock(CLOCK_MONOTONIC), used = read_clock(cpu);
        double budget = burst;
        while (on) {
            double now = read_clock(CLOCK_MONOTONIC), c = read_clock(cpu);
            budget += (now - last) * share - (c - used);
            if (budget > burst)
                budget = burst;
            last = now, used = c;
            if (budget >= 0.)
                continue;
            double s = (burst - budget) / share;
            nap.tv_sec = s, nap.tv_nsec = (s - nap.tv_sec) * 1e9;
            asleep = 1;
            pthread_kill(planner, SIGUSR2);
            while (asleep)
                usleep(20);
        }
    }
    return NULL;
}
__attribute__((constructor)) static void start(void) {
    struct sigaction a = { .sa_handler = doze, .sa_flags = SA_RESTART };
    struct sigaction b = { .sa_handler = toggle, .sa_flags = SA_RESTART };
    pthread_t t;
    if (!getenv("STALLSIM_SHARE"))
        return;
    planner = pthread_self();
    sigaction(SIGUSR2, &a, NULL);
    sigaction(SIGUSR1, &b, NULL);
    pthread_create(&t, NULL, watch, NULL);
}
'''

MARGIN_LOGGER = '''
import time

_unlogged_advance = ToolHead._advance_flush_time
_unlogged_process = ToolHead._process_moves
def _advance_flush_time(self, flush_time):
    kind = "step"
    due = self.last_flush_time if self.stallsim_moving else None
    if self.stallsim_start is not None:
        kind, due = "start", self.stallsim_start
    pending = self.step_gen_time > self.last_flush_time
    _unlogged_advance(self, flush_time)
    self.stallsim_moving = self.step_gen_time > self.last_flush_time
    if kind == "start" and self.last_flush_time < due:
        return
    self.stallsim_start = None
    if kind == "start":
        logging.info("stallsim: start took %.2f ms of CPU",
                     (time.thread_time() - self.stallsim_cpu) * 1000.)
    if due is None or not pending:
        return
    margin = due - self.mcu.estimated_print_time(self.reactor.monotonic())
    if margin < self.stallsim_least.get(kind, 9.):
        self.stallsim_least[kind] = margin
        logging.info("stallsim: %s margin %.3f state=%s lookahead=%d", kind,
                     margin, self.special_queuing_state or "main",
                     len(self.lookahead.queue))
def _process_moves(self, moves):
    sync = self._calc_print_time
    def _calc_print_time():
        before = self.print_time
        sync()
        if self.print_time > before:
            self.stallsim_start = self.print_time
            self.stallsim_cpu = time.thread_time()
    self._calc_print_time = _calc_print_time
    try:
        _unlogged_process(self, moves)
    finally:
        del self._calc_print_time
ToolHead._advance_flush_time = _advance_flush_time
ToolHead._process_moves = _process_moves
ToolHead.stallsim_moving = False
ToolHead.stallsim_start = None
ToolHead.stallsim_least = {}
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


# The print's own kinematics, for a head that is still travelling when the file
# goes on. Motion values are the printer's; pins and endstops are stand-ins.
RESUME_CONFIG = '''
[mcu]
serial: {work}/mcu.tty
restart_method: command

[printer]
kinematics: corexy
max_velocity: 600
max_accel: 30000
max_z_velocity: 20
max_z_accel: 300

[stepper_x]
step_pin: gpio20
dir_pin: gpio21
endstop_pin: gpio22
microsteps: 16
rotation_distance: 40.4
position_endstop: 0
position_max: 300

[stepper_y]
step_pin: gpio23
dir_pin: gpio24
endstop_pin: gpio25
microsteps: 16
rotation_distance: 40.4
position_endstop: 0
position_max: 300

[stepper_z]
step_pin: gpio26
dir_pin: gpio27
endstop_pin: gpio28
microsteps: 16
rotation_distance: 8
position_endstop: 0
position_max: 300

[input_shaper]
shaper_type: mzv
shaper_freq_x: 60.0
shaper_freq_y: 72.8

[force_move]
enable_force_move: True

[respond]

[virtual_sdcard]
path: {work}

[idle_timeout]
timeout: 3600

[ff_print]

[exclude_object]

[fan_generic fanM106]
pin: gpio6

[gcode_macro M106]
gcode:
    SET_FAN_SPEED FAN=fanM106 SPEED={{ params.S|default(255)|float / 255.0 }}

[extruder]
step_pin: gpio10
dir_pin: gpio11
microsteps: 16
rotation_distance: 19.15
nozzle_diameter: 0.4
filament_diameter: 1.75
heater_pin: gpio13
sensor_type: Generic 3950
sensor_pin: analog1
control: watermark
min_temp: 0
max_temp: 300
min_extrude_temp: 0
max_extrude_cross_section: 800
max_extrude_only_distance: 500
pressure_advance: 0.045
pressure_advance_smooth_time: 0.02

# Heads that are at temperature: the wait is over as soon as it starts.
[gcode_macro M104]
rename_existing: M104.1
gcode:
[gcode_macro M109]
rename_existing: M109.1
gcode:

[gcode_macro T0]
gcode:
    _RESUME

[gcode_macro T2]
gcode:
    _RESUME

# What a change ends in: a stop at the dock, then AFC's Z, XY and Z moves back
# to the print, still under way when the file's next lines are read.
[gcode_macro _RESUME]
gcode:
    {{% set p = printer.gcode_move.gcode_position %}}
    SET_VELOCITY_LIMIT ACCEL=8640 MINIMUM_CRUISE_RATIO=0 SQUARE_CORNER_VELOCITY=20
    G90
    G1 X{away_x} Y{away_y} F30000
    M400
    # The dock and grab switches are gcode_buttons: their scripts come due in
    # the middle of the change and wait for the G-code lock until it is over.
    UPDATE_DELAYED_GCODE ID=dock_switch DURATION=0.1
    G4 P500
    M400
    SET_VELOCITY_LIMIT ACCEL=10000 MINIMUM_CRUISE_RATIO=0.5 SQUARE_CORNER_VELOCITY=9
    G1 Z{{p.z + 0.25}} F1200
    G1 X{{p.x}} Y{{p.y}} F30000
    G1 Z{{p.z}} F1200
    # AFC logs and counts the change once the moves are queued.
    {{% for i in range(5) %}}
    M118 change done
    {{% endfor %}}

[delayed_gcode dock_switch]
gcode:

[gcode_macro FF_BEFORE_PRINT_START]
gcode:
    SET_KINEMATIC_POSITION X=146 Y=138 Z=17
    G90
    M83
    SET_VELOCITY_LIMIT ACCEL=10000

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


def forgive_pauses(tree):
    """Linux pauses the MCU process for milliseconds, which happens to no real
    board, and a step already queued is then late through no fault of klippy's.
    Steps klippy sends late still fail, as "Timer too close"."""
    path = os.path.join(tree, 'src', 'stepper.c')
    with open(path) as f:
        text = f.read()
    limit = 'if (diff < (int32_t)-timer_from_us(%d))'
    if limit % 100000 in text:
        return
    assert text.count(limit % 1000) == 1
    with open(path, 'w') as f:
        f.write(text.replace(limit % 1000, limit % 100000))


def build(patched=True):
    """A copy of the pinned klippy with our extras, and its linux MCU."""
    base = os.path.join(ROOT, 'work', 'creator5-sim')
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
    forgive_pauses(tree)
    shutil.copytree(OVERLAY, os.path.join(tree, 'klippy'), dirs_exist_ok=True)
    # toolhead.py from the pinned archive: as shipped, with our patch, or bare.
    sys.path.insert(0, os.path.join(ROOT, 'tools', 'creator5-sim'))
    from setup import patch_klipper
    patch_klipper(pathlib.Path(tree), pathlib.Path(
        ROOT, 'vendor', 'klipper-%s.tar.gz' % version), patched)
    share_clock(tree)
    # Harness-only: every fan change that goes on its way to the MCU.
    with open(os.path.join(tree, 'klippy', 'extras', 'output_pin.py'),
              'r+') as f:
        if FAN_COUNTER not in f.read():
            f.write(FAN_COUNTER)
    with open(os.path.join(tree, 'klippy', 'toolhead.py'), 'a') as f:
        f.write(MARGIN_LOGGER)
    # Harness-only, in the copy: how long the print-start parse itself takes.
    with open(os.path.join(tree, 'klippy', 'extras', 'ff_print.py'), 'a') as f:
        f.write(PARSE_TIMER)
    elf = os.path.join(tree, 'out', 'klipper.elf')
    for target in (['olddefconfig'], []):
        subprocess.run(['make', '-j8'] + target, cwd=tree, check=True,
                       stdout=subprocess.DEVNULL)
    slow = os.path.join(tree, 'out', 'slow.so')
    with open(slow[:-2] + 'c', 'w') as f:
        f.write(SLOW_C)
    subprocess.run(['gcc', '-O2', '-shared', '-fPIC', '-pthread', '-o', slow,
                    slow[:-2] + 'c'], check=True)
    return tree, elf, slow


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


def cut_window(source, path, start, size, shift=0):
    """Part of a sliced file from a read boundary of virtual_sdcard on, so its
    lines reach klippy in the same 8 KB blocks as on the printer."""
    assert start % 8192 == 0
    with open(source, 'rb') as f:
        f.seek(start)
        data = f.read(size)
    head = data.index(b'\n')
    with open(path, 'wb') as f:
        f.write(b';' * (head + shift) + data[head:data.rindex(b'\n') + 1])


def make_resume_gcode(path, changes=8, moves=700):
    """Tool changes, each followed by the short moves of a detailed layer. The
    padding walks the change across the 8 KB blocks virtual_sdcard reads."""
    with open(path, 'w') as f:
        for change in range(changes):
            f.write(';' * (change * 8192 // changes) + '\n')
            f.write('T%d\nM109 S245\nSET_PRESSURE_ADVANCE ADVANCE=0.045\n'
                    'G1 X146.5 Y138.2 F30000\nG1 F9000\n' % (change % 2 * 2))
            for i in range(moves):
                angle = i * .35
                f.write('G1 X%.3f Y%.3f E.00452\n'
                        % (146 + 1.2 * math.cos(angle) + i * .002,
                           138 + 1.2 * math.sin(angle)))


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
    p.add_argument('--resume', choices=['toolchange', 'pause'],
                   help='print detail after a travel that is still under way:'
                        ' back from the dock, or after a mere stop in place')
    p.add_argument('--window', type=int, default=0,
                   help='with --resume --gcode: start at this byte of the file')
    p.add_argument('--shift', type=int, default=0,
                   help='with --window: move the file against the 8 KB blocks')
    p.add_argument('--window-size', type=int, default=200000)
    p.add_argument('--gcode', help='print this file instead of a generated one')
    p.add_argument('--cpu', type=float, default=100 / SLOWDOWN,
                   help='klippy CPU quota, percent of one host core')
    p.add_argument('--unpatched', action='store_true',
                   help='control: leave pkgs/klipper/step-supply.patch out')
    p.add_argument('--core', type=int,
                   default=int(os.environ.get('STALLSIM_CORE', 0)),
                   help='first of the three host cores klippy is pinned to')
    p.add_argument('--watch', type=float, default=30,
                   help='seconds to watch after the print is started')
    a = p.parse_args()

    os.makedirs(WORK, exist_ok=True)
    tree, elf, slow = build(not a.unpatched)
    name = 'print.gcode'
    if a.cancel_after is not None:
        make_object_gcode(os.path.join(WORK, name), 60000, a.fan_every)
    elif a.resume and a.gcode:
        cut_window(a.gcode, os.path.join(WORK, name), a.window, a.window_size,
                   a.shift)
    elif a.resume:
        make_resume_gcode(os.path.join(WORK, name))
    elif a.gcode:
        shutil.copy(a.gcode, os.path.join(WORK, name))
    else:
        make_gcode(os.path.join(WORK, name), a.size_mb,
                   not a.no_tower_keys, a.tower)
    with open(os.path.join(WORK, 'printer.cfg'), 'w') as f:
        away = {'toolchange': (250, 155.6), 'pause': (146.5, 138.2)}
        away_x, away_y = away.get(a.resume, (0, 0))
        f.write((RESUME_CONFIG if a.resume else CONFIG).format(
            work=WORK, away_x=away_x, away_y=away_y))
    log, uds = os.path.join(WORK, 'klippy.log'), os.path.join(WORK, 'uds')
    for path in (log, uds):
        if os.path.exists(path):
            os.unlink(path)

    os.environ['STALLSIM_BLOCK'] = str(a.block)
    mcu = subprocess.Popen([elf, '-I', os.path.join(WORK, 'mcu.tty')])
    host = None
    try:
        time.sleep(.5)
        host = subprocess.Popen(
            # Two cores as on the printer, and one for the throttle.
            ['taskset', '-c', '%d-%d' % (a.core, a.core + 2),
             'env', 'LD_PRELOAD=' + slow, 'STALLSIM_SHARE=%f' % (a.cpu / 100),
             sys.executable,
             os.path.join(tree, 'klippy', 'klippy.py'),
             os.path.join(WORK, 'printer.cfg'), '-l', log, '-a', uds,
             '-I', os.path.join(WORK, 'printer.tty')])
        deadline = time.monotonic() + 90
        while True:
            if os.path.exists(uds):
                api = Api(uds)
                state = api.wait(api.send('info'), 30)['result']['state']
                if state == 'ready':
                    break
            if time.monotonic() > deadline or host.poll() is not None:
                sys.exit('klippy did not become ready, see %s' % log)
            time.sleep(.5)

        # The bed is hot before the print, as after a preheat.
        if not a.resume:
            api.wait(api.send('gcode/script', script='M140 S60'), 30)
        os.kill(host.pid, signal.SIGUSR1)
        time.sleep(5)
        print('klippy at %.1f%% of a host core, bed heating' % a.cpu)

        api.send('gcode/script', script='SDCARD_PRINT_FILE FILENAME=' + name)
        start = time.monotonic()
        probe, worst, shutdown = Api(uds), 0., None
        cancel_at = a.cancel_after
        while time.monotonic() - start < a.watch and shutdown is None:
            sent = time.monotonic()
            try:
                info = probe.wait(probe.send('info'), a.watch)['result']
            except OSError as e:
                shutdown = str(e)
                break
            worst = max(worst, time.monotonic() - sent)
            if cancel_at is not None and time.monotonic() - start > cancel_at:
                api.send('gcode/script', script='EXCLUDE_OBJECT NAME=PART')
                cancel_at = None
            if info['state'] != 'ready':
                shutdown = info['state_message']
            time.sleep(.1)
        print('longest the reactor did not answer: %.2f s' % worst)
        print('result: %s' % (shutdown or 'still ready after %.0f s' % a.watch))
    finally:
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
    if a.resume:
        text = open(log, errors='replace').read()
        for kind in ('step', 'start'):
            margins = re.findall(r'stallsim: %s margin (\S+)' % kind, text)
            print('least %s margin: %s s'
                  % (kind, margins[-1] if margins else '?'))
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


main()
