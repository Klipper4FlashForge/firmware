"""Bench controls for filament scenarios, loaded beside creator5_sim.

It changes only what a person does to the hardware -- a head already on the
carriage, filament pulled out of or pushed into a head's switch -- and records
what klippy did about it.
"""
import json
from pathlib import Path
import time


class FilamentBench:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.output = Path(config.get('output'))
        self.messages, self.snapshots = [], {}
        gcode = self.printer.lookup_object('gcode')
        for name in ['MOUNT', 'FILAMENT', 'SNAPSHOT', 'SETTLE']:
            gcode.register_command('BENCH_' + name, getattr(self, 'cmd_' + name))
        gcode.register_output_handler(self.messages.append)
        self.printer.register_event_handler('klippy:disconnect', self.write)

    def cmd_MOUNT(self, gcmd):
        sim = self.printer.lookup_object('creator5_sim')
        sim.toolhead.wait_moves()
        tool = gcmd.get_int('TOOL')
        sim.mounted, sim.locked = tool, True
        sim.docked[tool] = False
        sim.toolhead.dwell(1.)

    def cmd_FILAMENT(self, gcmd):
        # The callback the head's switch button drives.
        head = self.printer.lookup_object('AFC_extruder e%d' % gcmd.get_int('TOOL'))
        head.tool_start_callback(self.printer.get_reactor().monotonic(),
                                 bool(gcmd.get_int('PRESENT')))

    def cmd_SETTLE(self, gcmd):
        # AFC writes its state file and the database from threads, and a
        # batch klippy exits before they drain.
        time.sleep(1.)

    def cmd_SNAPSHOT(self, gcmd):
        now = self.printer.get_reactor().monotonic()
        targets, lanes = [], []
        for i in range(4):
            heater = self.printer.lookup_object('heaters').lookup_heater(
                'extruder%d' % i if i else 'extruder')
            targets.append(heater.target_temp)
            lane = self.printer.lookup_object('AFC_lane e%d' % i).get_status(now)
            lanes.append({key: lane[key] for key in
                          ('material', 'color', 'extruder_temp')})
        self.snapshots[gcmd.get('TAG')] = dict(targets=targets, lanes=lanes)

    def write(self):
        self.output.write_text(json.dumps(
            dict(snapshots=self.snapshots, messages=self.messages)))


def load_config(config):
    return FilamentBench(config)
