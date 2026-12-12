#!/usr/bin/env python3
"""Run filament G-code through pinned Klipper + AFC and the shipped macros.

Reads {"boots": [gcode, ...], "lanes": {...}, "database": {...}} on stdin and
prints one result per boot. The boots share AFC's state file and Moonraker's
database, so a second boot is a restart. Reuses tools/creator5-sim's printer;
on top of it go the shipped ff-filament.cfg and _FF_NOZZLE_CLEAN, which the
toolchange simulator stubs out or does not load.

Run with the simulator's Python, not the test runner's.
"""
import argparse
import configparser
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[2]
SIM = ROOT / 'tools/creator5-sim'
sys.path.insert(0, str(SIM))
import run  # noqa: E402
from setup import prepare  # noqa: E402

CONFIG = ROOT / 'pkgs/klipper-config/payload/config'


class Database(BaseHTTPRequestHandler):
    """The slice of Moonraker's database API that AFC speaks, with memory."""
    store = {}

    def log_message(self, *args):
        pass

    def respond(self):
        url = urlparse(self.path)
        raw = self.rfile.read(int(self.headers.get('Content-Length') or 0))
        body = {}
        if url.path == '/server/config':
            body = {'config': {}, 'orig': {}}
        elif url.path == '/server/info':
            body = {'klippy_connected': True, 'klippy_state': 'ready'}
        elif url.path == '/server/database/item':
            if self.command == 'POST':
                item = json.loads(raw)
                self.store.setdefault(item['namespace'], {})[item['key']] = item['value']
            elif self.command == 'DELETE':
                item = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
                self.store.get(item['namespace'], {}).pop(item['key'], None)
            else:
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                body = {'value': self.store.get(query.get('namespace'), {})
                        if 'key' not in query else {}}
        data = json.dumps({'result': body}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_DELETE = respond


def printer_config(output, port):
    args = argparse.Namespace(overrides=None, print_macros=False,
                              **dict(run.DEFAULTS, sensor_delay=0.))
    run.config(output, port, args)
    shipped = configparser.RawConfigParser(strict=False)
    shipped.read(CONFIG / 'ff-print-macros.cfg')
    clean = shipped.get('gcode_macro _FF_NOZZLE_CLEAN', 'gcode').strip()
    extra = [f'[include {CONFIG / "ff-filament.cfg"}]',
             '[fan_generic chamber_fan]\npin: gpio200',
             '[fan_generic chamber_loop_fan]\npin: gpio201',
             '[gcode_macro M106]\ngcode:\n',
             '[gcode_macro _FF_NOZZLE_CLEAN]\ngcode:\n' +
             '\n'.join('    ' + line for line in clean.splitlines()),
             # The printer's own extruder sections (FlashForge's) allow the
             # long feeds; klippy's default stops at 50 mm.
             *[f'[{name}]\nmax_extrude_only_distance: 500'
               for name in ('extruder', 'extruder1', 'extruder2', 'extruder3')],
             f'[filament_bench]\noutput: {output / "bench.json"}']
    with (output / 'printer.cfg').open('a') as config:
        config.write('\n' + '\n'.join(extra) + '\n')


def boot(output, klipper, gcode):
    (output / 'bench.json').unlink(missing_ok=True)
    (output / 'scenario.gcode').write_text(
        'PREP\nSET_KINEMATIC_POSITION X=150 Y=150 Z=10\n' + gcode + '\nBENCH_SETTLE\n')
    result = subprocess.run(
        [sys.executable, str(SIM / 'host.py'), str(klipper), str(output / 'printer.cfg'),
         '-i', str(output / 'scenario.gcode'), '-o', str(output / 'mcu.commands'),
         '-d', str(klipper / 'out/klipper.dict'), '-l', str(output / 'klippy.log')],
        timeout=60, capture_output=True, text=True)
    bench = output / 'bench.json'
    if not bench.exists():
        raise SystemExit((output / 'klippy.log').read_text()[-6000:] + result.stderr)
    if os.environ.get('FILAMENT_BENCH_LOG'):
        with open(os.environ['FILAMENT_BENCH_LOG'], 'a') as log:
            log.write((output / 'klippy.log').read_text())
    data = json.loads(bench.read_text())
    data['state'] = json.loads((output / 'AFC/AFC.var.unit').read_text())['Tools']
    data['lane_data'] = json.loads(json.dumps(Database.store.get('lane_data', {})))
    return data


def main():
    spec = json.load(sys.stdin)
    # prepare() runs a noisy make; keep it off the result stream.
    results_out = os.fdopen(os.dup(1), 'w')
    os.dup2(2, 1)
    klipper = prepare()
    shutil.copy2(Path(__file__).with_name('filament_bench_extra.py'),
                 klipper / 'klippy/extras/filament_bench.py')
    Database.store = spec.get('database', {})
    server = ThreadingHTTPServer(('127.0.0.1', 0), Database)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with tempfile.TemporaryDirectory(prefix='filament-bench-') as directory:
            output = Path(directory)
            printer_config(output, server.server_port)
            # run.config seeds every lane with PLA at an explicit 220 C, which
            # would outrank any material. Start from what the caller says.
            state_file = output / 'AFC/AFC.var.unit'
            state = json.loads(state_file.read_text())
            for name, lane in state['Tools'].items():
                state['Tools'][name] = dict(map=lane['map'], tool_loaded=True,
                                            **spec.get('lanes', {}).get(name, {}))
            state_file.write_text(json.dumps(state))
            results = [boot(output, klipper, gcode) for gcode in spec['boots']]
    finally:
        server.shutdown()
    json.dump(results, results_out)
    results_out.close()


if __name__ == '__main__':
    main()
