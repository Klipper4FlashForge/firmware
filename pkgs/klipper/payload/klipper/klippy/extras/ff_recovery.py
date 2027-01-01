# Power-loss recovery: carry on a print that a power cut or a Klipper
# shutdown interrupted.
#
# SAVING. While a file prints, the state just after one of its extruding lines
# is sampled about once a second. A sample becomes the record only once the
# MCU has executed that line: the file position alone runs ahead of the nozzle
# by everything still queued. The record is one small file, replaced every
# `interval` seconds by a thread, because an fsync can hold the reactor for
# longer than Klipper's timers allow. A new layer is recorded at once: it soon
# covers the last point, and the nozzle would then touch one layer higher than
# that point was printed. The record goes when the job ends or another starts.
#
# RECOVERING. The nozzle may be frozen into the part, X and Y are unknown, and
# Z cannot be homed: that needs a clear bed. So the bed is taken to be where
# the record says it was:
#
#   RECOVER_PRINT           heat, lift, home X/Y, mount the head, put back its
#                           frame and the bed mesh, load the file as a paused
#                           print, purge, RESUME
#
# The saved height is used only while it is certainly right. Of the two errors,
# a bed believed closer than it is prints in the air; one believed further away
# drives the nozzle into the part. So before anything that could leave the
# record claiming more room than there is (the return from a tool change, a
# file move below the recorded height, a move after the head changed), it is
# marked `unsure`, and the move waits until that is on disk. The next sample
# makes it sure again. The lifted height of a tool change is recorded once the
# lift is done, but the dock moves that follow change the head's frame and mark
# it unsure again, so a cut during a change asks for the touch.
#
# The height is not used when the record is `unsure` (also after a pause, or an
# interrupted recovery), or when the owner does not want it used (ADJUST=1):
#
#   RECOVER_PRINT           stops above the last point instead
#   RECOVER_PRINT_MOVE Z=   the owner lowers the nozzle until it touches
#   RECOVER_PRINT_RESUME    the touch is the height that point was printed at;
#                           carry on from there
#   RECOVER_PRINT_DISCARD   forget the print

import json
import logging
import os
import threading

FINISHED_STATES = ('complete', 'cancelled', 'error')
MOVE_COMMANDS = ('G0', 'G1', 'G2', 'G3')
SAMPLE_TIME = 1.
# Extruding this far above or below the last sample is a new layer.
LAYER_CHANGE = .05
SCHEMA = 1


class RecordFile:
    """The record on disk. save() and clear() return at once; a thread does
    them in order, and only the newest of what is waiting."""

    def __init__(self, directory):
        self.path = os.path.join(directory, 'print.json')
        self.condition = threading.Condition()
        self.pending = []
        self.closing = False
        self.busy = False
        self.stale = False          # a write failed and the old record stayed
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def load(self):
        try:
            with open(self.path) as f:
                record = json.load(f)
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            logging.exception("ff_recovery: cannot read %s", self.path)
            return None
        return record if record.get('schema') == SCHEMA else None

    def save(self, record):
        self._queue(record)

    def clear(self):
        self._queue(None)

    def done(self):
        """Whether all that was queued is on disk."""
        with self.condition:
            return not (self.pending or self.busy)

    def _queue(self, record):
        with self.condition:
            self.pending = [record]
            self.condition.notify_all()

    def close(self):
        """Finish what is waiting and end the thread: a RESTART reads the
        file again in the same process."""
        with self.condition:
            self.closing = True
            self.condition.notify_all()
        self.thread.join(5.)

    def _run(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.pending or self.closing)
                if not self.pending:
                    return
                record = self.pending.pop()
                self.busy = True
            try:
                self._write(record)
                self.stale = False
            except Exception:
                logging.exception("ff_recovery: cannot write %s", self.path)
                # No record is better than an old one with a wrong height.
                try:
                    os.unlink(self.path)
                except OSError:
                    self.stale = os.path.exists(self.path)
            with self.condition:
                self.busy = False

    def _write(self, record):
        directory = os.path.dirname(self.path)
        if record is None:
            if not os.path.exists(self.path):
                return
            os.unlink(self.path)
        else:
            os.makedirs(directory, exist_ok=True)
            partial = self.path + '.new'
            with open(partial, 'w') as f:
                json.dump(record, f)
                f.flush()
                os.fsync(f.fileno())
            os.rename(partial, self.path)
        # The rename and the unlink are durable once the directory is.
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def ends_with_line(path, position, line):
    """Whether the file has this line right before the position. It does not
    when a macro in the file made the move: the state is then from the middle
    of the macro, which the file cannot carry on from."""
    try:
        with open(path, 'rb') as f:
            f.seek(max(0, position - 1024))
            before = f.read(position - f.tell())
    except OSError:
        return False
    return before.decode('utf-8', 'replace').strip() \
        .rpartition('\n')[2].strip() == line


class FFRecovery:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object('gcode')
        self.enabled = config.getboolean('enabled', True)
        self.interval = config.getfloat('interval', 5., minval=SAMPLE_TIME)
        # Above the part while X and Y home and heads change.
        self.lift = config.getfloat('lift', 10., above=0.)
        # Where the nozzle stops for the owner to take over.
        self.hover = config.getfloat('hover', 5., above=0.)
        self.touch_temp = config.getfloat('touch_temp', 150., minval=0.)
        self.purge_macro = config.get('purge_macro', '_FF_RECOVERY_PURGE')
        self.cancel_macro = config.get('cancel_macro', '_FF_RECOVERY_CANCEL')
        self.file = RecordFile(config.get('path'))

        self.wanted = False         # sample the next extruding line
        # [print time or None, record, is a new layer], oldest first
        self.sampled = []
        self.executed = None        # the newest record the MCU has finished
        self.urgent = False         # it is a new layer: write it now
        self.layer_z = 0.           # the height of the last sample, and
        self.top = 0.               # the highest one printed, as gcode_move's
        self.written_at = 0.
        self.tracking = False       # a job is printing and is being recorded
        self.resuming = False       # the job about to print is the recovered one
        self.record = None          # what RECOVER_PRINT would carry on
        self.saved = None           # the record last given to the file
        self.touching = False       # RECOVER_PRINT ran, height not confirmed
        self.stopped = False        # Klipper is shut down: the record stands

        self.printer.register_event_handler('klippy:connect', self._connect)
        self.printer.register_event_handler('klippy:ready', self._ready)
        self.printer.register_event_handler('klippy:shutdown', self._shutdown)
        self.printer.register_event_handler('klippy:disconnect',
                                            self.file.close)
        for name in ('RECOVER_PRINT', 'RECOVER_PRINT_MOVE',
                     'RECOVER_PRINT_RESUME', 'RECOVER_PRINT_DISCARD'):
            self.gcode.register_command(
                name, getattr(self, 'cmd_' + name),
                desc=getattr(self, 'cmd_%s_help' % name))

    def _object(self, name):
        return self.printer.lookup_object(name, None)

    def _status(self, name):
        obj = self._object(name)
        return obj.get_status(self.reactor.monotonic()) if obj else {}

    def get_status(self, eventtime):
        record = self.record or {}
        return {'available': bool(record), 'touching': self.touching,
                'filename': record.get('filename'),
                'layer': record.get('layer', [None])[0]}

    # ---------------- saving ----------------

    def _connect(self):
        self.vsd = self.printer.lookup_object('virtual_sdcard')
        self.move = self.printer.lookup_object('gcode_move')
        self.toolhead = self.printer.lookup_object('toolhead')
        self.mcu = self.printer.lookup_object('mcu')
        if not self.enabled:
            return
        self.afc = self._object('AFC')
        if self.afc is not None:
            self.afc.move_z_pos = self._watch_lift(self.afc.move_z_pos)
            self.afc.restore_pos = self._watch_return(self.afc.restore_pos)
        for name in MOVE_COMMANDS:
            handler = self.gcode.register_command(name, None)
            if handler is not None:
                self.gcode.register_command(name, self._watch(handler))

    def _watch(self, handler):
        def move(gcmd):
            if self.tracking and self._misleads(gcmd):
                self._invalidate()
            handler(gcmd)
            if self.tracking and not self.stopped:
                self._moved(gcmd)
        return move

    def _misleads(self, gcmd):
        """Whether this move could leave a record with a wrong height."""
        records = [r for r in [self.saved, self.executed]
                   + [sample[1] for sample in self.sampled]
                   if r is not None and not r.get('unsure')]
        if not records:
            return False
        changer = self._object('ff_toolchange')
        if changer is not None and any(
                r.get('tool') != changer.gcode_transform.tool
                for r in records):
            return True
        if 'Z' not in gcmd.get_command_parameters():
            return False
        # A lifted height: any Z move ends it.
        if any(r.get('z') is not None for r in records):
            return True
        base = self.move.base_position[2] if self.move.absolute_coord \
            else self.move.last_position[2]
        target = base + gcmd.get_float('Z')
        return any(target < r['gcode']['last_position'][2] - LAYER_CHANGE
                   for r in records)

    def _watch_lift(self, move_z_pos):
        """AFC lifts the bed away to change tools, and waits for it."""
        def lift(z_amount, string="", wait_moves=False):
            result = move_z_pos(z_amount, string, wait_moves)
            if (wait_moves and self.tracking and self.afc.in_toolchange
                    and self._status('print_stats').get('state') != 'paused'):
                # Every sampled move has run: the newest is the last one.
                self._collect(self.reactor.monotonic())
                # Not an unsure record with nothing newer: the part may have
                # grown past the point it holds.
                if self.executed is not None or (
                        self.saved and not self.saved.get('unsure')):
                    self._amend(z=self.toolhead.get_position()[2],
                                unsure=False)
            return result
        return lift

    def _watch_return(self, restore_pos):
        """AFC goes back to the print: the bed comes down, in the new head's
        frame."""
        def back(*args, **kwargs):
            if self.tracking:
                self._invalidate()
            return restore_pos(*args, **kwargs)
        return back

    def _invalidate(self):
        """Mark the record's height unsure, and wait until that is on disk:
        only then may the move run."""
        self.sampled = []
        newest = self.executed or self.saved
        if newest is not None and (self.executed is not None
                                   or not newest.get('unsure')):
            self._amend(unsure=True, z=None)
        deadline = self.reactor.monotonic() + 10.
        while not self.file.done() and self.reactor.monotonic() < deadline:
            self.reactor.pause(self.reactor.monotonic() + .01)
        if not self.file.done() or self.file.stale:
            raise self.printer.command_error(
                "ff_recovery: cannot update the power-loss record")

    def _amend(self, **changes):
        """Write the newest record again with these changes."""
        record = self.executed or self.saved
        if record is None:
            return
        self.executed, self.urgent = None, False
        if 'file' not in record:
            try:
                stat = os.stat(record['path'])
            except OSError:
                return
            record['file'] = [stat.st_size, stat.st_mtime]
        self.saved = dict(record, **changes)
        self.file.save(self.saved)

    def _ready(self):
        self.record = self.file.load()
        if self.enabled:
            self.reactor.register_timer(self._poll,
                                        self.reactor.monotonic() + SAMPLE_TIME)
        if self.record is not None:
            # Late enough for the web interfaces to be listening.
            self.reactor.register_callback(
                self._offer, self.reactor.monotonic() + 10.)

    def _moved(self, gcmd):
        params = gcmd.get_command_parameters()
        if (not self.vsd.is_cmd_from_sd() or 'E' not in params
                or not ('X' in params or 'Y' in params)):
            return
        z = self.move.last_position[2]
        self.top = max(self.top, z)
        new_layer = abs(z - self.layer_z) > LAYER_CHANGE
        if self.wanted or new_layer:
            self._sample(gcmd, z, new_layer)

    def _sample(self, gcmd, z, new_layer):
        """After an extruding move: can the print carry on from here?"""
        afc, changer = self._object('AFC'), self._object('ff_toolchange')
        if (getattr(afc, 'in_toolchange', False)
                or getattr(changer, 'changing', False)):
            return
        objects = self._status('exclude_object')
        if objects.get('current_object') in objects.get('excluded_objects', ()):
            return
        if not ends_with_line(self.vsd.file_path(),
                              self.vsd.get_file_position(),
                              gcmd.get_commandline()):
            return
        self.wanted, self.layer_z = False, z
        sample = [None, self._describe(gcmd.get_commandline(), objects),
                  new_layer]
        self.sampled.append(sample)

        def finished(print_time):
            sample[0] = print_time
        self.toolhead.register_lookahead_callback(finished)

    def _describe(self, line, objects):
        eventtime = self.reactor.monotonic()
        path = self.vsd.file_path()
        head = self.toolhead.get_status(eventtime)
        stats = self._status('print_stats').get('info') or {}
        changer = self._object('ff_toolchange')
        extruders = {}
        for name, obj in self.printer.lookup_objects('extruder'):
            status = obj.get_status(eventtime)
            extruders[name] = [status.get('pressure_advance'),
                               status.get('smooth_time')]
        return {
            'schema': SCHEMA,
            'filename': os.path.relpath(path, self.vsd.sdcard_dirname),
            'path': path,
            # The line this follows, and the position after it.
            'line': line,
            'position': self.vsd.get_file_position(),
            'machine': list(self.toolhead.get_position()),
            # How far the part stands above this point.
            'above': self.top - self.move.last_position[2],
            'gcode': {
                'absolute_coord': self.move.absolute_coord,
                'absolute_extrude': self.move.absolute_extrude,
                'base_position': list(self.move.base_position),
                'last_position': list(self.move.last_position),
                'homing_position': list(self.move.homing_position),
                'speed': self.move.speed,
                'speed_factor': self.move.speed_factor,
                'extrude_factor': self.move.extrude_factor},
            'tool': changer.gcode_transform.tool if changer else None,
            # With any babystep the head has had since Klipper started.
            'offset_z': changer.offset_z[changer.gcode_transform.tool]
            if changer and changer.gcode_transform.tool is not None else None,
            'job_z': changer.job_z if changer else 0.,
            'extruder': head['extruder'],
            'heaters': {name: heater.target_temp for name, heater
                        in self._object('heaters').heaters.items()}
            if self._object('heaters') else {},
            'fans': {name.split(None, 1)[-1]:
                     fan.get_status(eventtime)['speed'] for name, fan
                     in self.printer.lookup_objects('fan_generic')},
            'limits': [head['max_velocity'], head['max_accel'],
                       head['square_corner_velocity'],
                       head['minimum_cruise_ratio']],
            'pressure_advance': extruders,
            'layer': [stats.get('current_layer'), stats.get('total_layer')],
            'objects': objects.get('objects', []),
            'excluded': objects.get('excluded_objects', []),
            'current_object': objects.get('current_object'),
            'mesh': self._mesh(),
        }

    def _mesh(self):
        mesh = getattr(self._object('bed_mesh'), 'z_mesh', None)
        if mesh is None:
            return None
        return {'name': mesh.get_profile_name(),
                'params': dict(mesh.get_mesh_params()),
                'points': mesh.get_probed_matrix()}

    def _poll(self, eventtime):
        if self.stopped:
            return self.reactor.NEVER
        state = self._status('print_stats').get('state')
        if state == 'printing' and not self.tracking:
            if not self.resuming:
                self._forget()
            self.tracking, self.resuming, self.record = True, False, None
        elif state in FINISHED_STATES and (self.tracking or self.resuming):
            self.tracking = self.resuming = False
            self._forget()
        elif state == 'standby':
            self.tracking = self.resuming = False
        if self.tracking:
            self._collect(eventtime)
            self.wanted = state == 'printing'
            if (self.executed is not None
                    and (self.urgent or
                         eventtime >= self.written_at + self.interval)):
                self._write(eventtime)
            # A pause lifts, and the owner may move the bed during it.
            if state == 'paused' and not (self.saved or {}).get('unsure', True):
                self._amend(unsure=True, z=None)
        return self.reactor.monotonic() + SAMPLE_TIME

    def _collect(self, eventtime):
        now = self.mcu.estimated_print_time(eventtime)
        while self.sampled and self.sampled[0][0] is not None \
                and self.sampled[0][0] <= now:
            _, self.executed, new_layer = self.sampled.pop(0)
            self.urgent = self.urgent or new_layer

    def _write(self, eventtime):
        record, self.executed = self.executed, None
        self.written_at, self.urgent = eventtime, False
        try:
            stat = os.stat(record['path'])
        except OSError:
            return
        record['file'] = [stat.st_size, stat.st_mtime]
        self.saved = record
        self.file.save(record)

    def _forget(self):
        self.wanted = self.touching = False
        self.sampled, self.executed, self.record = [], None, None
        self.saved = None
        self.written_at = self.layer_z = self.top = 0.
        self.urgent = False
        self.file.clear()

    def _shutdown(self):
        self.wanted = False
        if self.tracking:
            eventtime = self.reactor.monotonic()
            self._collect(eventtime)
            if self.executed is not None:
                self._write(eventtime)
        self.stopped = True

    # ---------------- recovering ----------------

    def _run(self, *lines):
        self.gcode.run_script_from_command('\n'.join(lines))

    def _prompt(self, title, text, buttons):
        for line in ['begin ' + title] + ['text ' + t for t in text] \
                + ['button ' + b for b in buttons] + ['show']:
            self.gcode.respond_raw('// action:prompt_' + line)

    def _close_prompt(self):
        self.gcode.respond_raw('// action:prompt_end')

    def _offer(self, eventtime):
        if self.record is None or self.touching or self.tracking \
                or self._status('print_stats').get('state') != 'standby':
            return
        layer, total = self.record['layer']
        where = ' at layer %s of %s' % (layer, total) if layer else ''
        self.gcode.respond_info(
            "%s was interrupted%s. RECOVER_PRINT carries on with it,"
            " RECOVER_PRINT_DISCARD forgets it."
            % (self.record['filename'], where))
        text = ['%s stopped%s.' % (self.record['filename'], where),
                'If the part is still on the bed, the print can carry on. The'
                ' printer heats up, lifts the nozzle and homes X and Y.']
        buttons = ['Carry on|RECOVER_PRINT|primary']
        if self.record.get('unsure'):
            text.append('The height is not certain, so it will ask you to'
                        ' lower the nozzle to the part.')
        else:
            buttons.append('Adjust height|RECOVER_PRINT ADJUST=1')
        self._prompt('Interrupted print', text,
                     buttons + ['Forget it|RECOVER_PRINT_DISCARD|error'])

    def _check(self, gcmd):
        """Everything that can be refused before the printer moves."""
        record = self.record
        if record is None:
            raise gcmd.error("There is no interrupted print to recover")
        if self._status('print_stats').get('state') in ('printing', 'paused'):
            raise gcmd.error("A print is running")
        try:
            stat = os.stat(record['path'])
        except OSError:
            raise gcmd.error("%s is gone, so its print cannot be recovered"
                             % record['filename'])
        if [stat.st_size, stat.st_mtime] != record['file']:
            raise gcmd.error("%s has changed since it was printed, so its"
                             " print cannot be recovered" % record['filename'])
        changer = self._object('ff_toolchange')
        if changer is None:
            return record, None
        mounted, reason = changer._current_tool_or_none()
        if mounted is None:
            raise gcmd.error("Cannot tell which head is mounted (%s). Seat the"
                             " heads by hand, then run RECOVER_PRINT again"
                             % reason)
        return record, mounted if mounted >= 0 else None

    def _heat(self, heater, target, wait=True):
        self._run('SET_HEATER_TEMPERATURE HEATER=%s TARGET=%.1f'
                  % (heater, target))
        if wait and target > 0.:
            self._run('TEMPERATURE_WAIT SENSOR=%s MINIMUM=%.1f'
                      % (heater, target - 2.))

    def _clearance(self, record):
        """From the last point to `lift` above everything printed: with
        objects printed one by one, a finished one may be the taller."""
        return record['above'] + self.lift

    def _raise(self, height, speed=5.):
        top = self.toolhead.get_status(
            self.reactor.monotonic())['axis_maximum'][2]
        z = min(self.toolhead.get_position()[2] + height, top)
        self.toolhead.manual_move([None, None, z], speed)
        self.toolhead.wait_moves()

    cmd_RECOVER_PRINT_help = "Prepare to carry on the interrupted print"

    def cmd_RECOVER_PRINT(self, gcmd):
        record, mounted = self._check(gcmd)
        adjust = bool(gcmd.get_int('ADJUST', 0) or record.get('unsure'))
        height = None if record.get('unsure') else record.get('z')
        if height is None:
            height = record['machine'][2]
        self._close_prompt()
        self.touching = False
        changer = self._object('ff_toolchange')
        targets = record['heaters']
        gcmd.respond_info("Heating the bed. Leave the part where it is.")
        self._run('SET_IDLE_TIMEOUT TIMEOUT=864000')
        extruders = set(record['pressure_advance'])
        for name, target in targets.items():
            if name not in extruders and name != 'heater_bed':
                self._heat(name, target, wait=False)
        if targets.get('heater_bed'):
            self._heat('heater_bed', targets['heater_bed'])
        # The mounted nozzle may be stuck in the part: melt it free. The bed
        # comes first, so the nozzle is not hot in one spot all that time.
        nozzle = record['extruder'] if changer is None else \
            None if mounted is None else changer._extruder_name(mounted)
        if nozzle is not None and nozzle in targets:
            self._heat(nozzle, targets[nozzle] or targets[record['extruder']])

        # Only so that Z can move up, and homing X/Y does not lift again.
        self._run('SET_KINEMATIC_POSITION Z=%.6f SET_HOMED=Z' % height)
        # Should the power go again, the bed is no longer where it says.
        self.record = dict(record, unsure=True, z=None)
        self.file.save(self.record)
        self._raise(self._clearance(record))
        if nozzle is not None and nozzle in targets:
            self._heat(nozzle, min(self.touch_temp, targets[nozzle]), False)
        self._run('G28 X Y')
        if changer is not None:
            if record['tool'] is not None:
                if record.get('offset_z') is not None:
                    changer.offset_z[record['tool']] = record['offset_z']
                self._run('SELECT_TOOL T=%d' % record['tool'])
            changer.job_z = record['job_z']
            changer._reset_gcode_position()
        self._restore_mesh(record['mesh'])

        self.move.saved_states['PAUSE_STATE'] = self._gcode_state(record)
        self._approach(record)
        if not adjust:
            self.toolhead.wait_moves()
            self.move.reset_last_position()
            self._carry_on(gcmd, record)
            return
        z = record['machine'][2] + self.hover
        if self.toolhead.get_position()[2] > z:
            self.toolhead.manual_move([None, None, z], 5.)
        self.toolhead.wait_moves()
        self.move.reset_last_position()
        self.touching = True
        gcmd.respond_info(
            "Lower the nozzle with RECOVER_PRINT_MOVE Z=-1, then Z=-0.1, until"
            " it just touches the part. Then run RECOVER_PRINT_RESUME.")
        self._prompt(
            'Find the part',
            ['Wipe any filament off the nozzle. Lower it until it just touches'
             ' the part, then carry on.'],
            ['Down 1 mm|RECOVER_PRINT_MOVE Z=-1',
             'Down 0.1 mm|RECOVER_PRINT_MOVE Z=-0.1',
             'Up 0.1 mm|RECOVER_PRINT_MOVE Z=0.1',
             'Up 1 mm|RECOVER_PRINT_MOVE Z=1',
             'It touches: carry on|RECOVER_PRINT_RESUME|primary',
             'Cancel|RECOVER_PRINT_DISCARD|error'])

    def _gcode_state(self, record):
        return {key: list(value) if isinstance(value, list) else value
                for key, value in record['gcode'].items()}

    def _approach(self, record):
        """Over the last point at the present height, clear of the docks."""
        if self._object('ff_toolchange') is not None:
            self._run('FF_RESUME_APPROACH')
        else:
            self.toolhead.manual_move(record['machine'][:2], 50.)

    def _restore_mesh(self, saved):
        bed_mesh = self._object('bed_mesh')
        if bed_mesh is None:
            return
        if saved is None:
            bed_mesh.set_mesh(None)
            return
        mesh = type_of_mesh(bed_mesh)(saved['params'], saved['name'])
        mesh.build_mesh(saved['points'])
        bed_mesh.set_mesh(mesh)

    def _need_touching(self, gcmd):
        if not self.touching:
            raise gcmd.error("Run RECOVER_PRINT first")

    cmd_RECOVER_PRINT_MOVE_help = "Move the nozzle up or down to find the part"

    def cmd_RECOVER_PRINT_MOVE(self, gcmd):
        self._need_touching(gcmd)
        distance = gcmd.get_float('Z', minval=-self.hover, maxval=self.hover)
        z = self.toolhead.get_position()[2] + distance
        self.toolhead.manual_move([None, None, z], 5.)
        self.move.reset_last_position()

    cmd_RECOVER_PRINT_RESUME_help = (
        "The nozzle touches the part: carry on with the interrupted print")

    def cmd_RECOVER_PRINT_RESUME(self, gcmd):
        self._need_touching(gcmd)
        record, mounted = self._check(gcmd)
        position = self.toolhead.get_position()
        if max(abs(position[i] - record['machine'][i]) for i in (0, 1)) > 1.:
            raise gcmd.error("The nozzle is no longer over the point the print"
                             " stopped at. Run RECOVER_PRINT again")
        if self._object('ff_toolchange') and mounted != record['tool']:
            raise gcmd.error("Another head is mounted now. Run RECOVER_PRINT"
                             " again")
        self._close_prompt()
        self._run('SET_KINEMATIC_POSITION Z=%.6f SET_HOMED=Z'
                  % record['machine'][2])
        self.touching = False
        self._raise(self._clearance(record))
        self._carry_on(gcmd, record)

    def _carry_on(self, gcmd, record):
        self._load_paused(gcmd, record)
        target = record['heaters'].get(record['extruder'], 0.)
        if self._object('gcode_macro ' + self.purge_macro):
            self._run('%s TEMP=%.1f' % (self.purge_macro, target))
        self._restore_settings(record)
        self._run('RESUME')

    def _load_paused(self, gcmd, record):
        """The file, where it stopped, as a print that PAUSE has paused."""
        self.vsd._reset_file()
        self.vsd._load_file(gcmd, record['filename'], check_subdirs=True)
        self.vsd.file_position = record['position']
        # Selecting a file forgets its objects.
        excluder = self._object('exclude_object')
        if excluder is not None:
            excluder.objects = record['objects']
            for name in record['excluded']:
                self._run('EXCLUDE_OBJECT NAME=%s' % name)
            if record['current_object']:
                self._run('EXCLUDE_OBJECT_START NAME=%s'
                          % record['current_object'])
        stats = self.printer.lookup_object('print_stats')
        stats.note_start()
        stats.note_pause()
        stats.info_current_layer, stats.info_total_layer = record['layer']
        ff_print = self._object('ff_print')
        if ff_print is not None:
            ff_print.adopt(record['path'])
        self.move.saved_states['PAUSE_STATE'] = self._gcode_state(record)
        pause = self.printer.lookup_object('pause_resume')
        pause.is_paused = pause.sd_paused = pause.pause_command_sent = True
        # What PAUSE leaves for RESUME to heat.
        if self._object('gcode_macro PAUSE'):
            for i, name in enumerate(['extruder', 'extruder1', 'extruder2',
                                      'extruder3']):
                self._run('SET_GCODE_VARIABLE MACRO=PAUSE VARIABLE=t%d'
                          ' VALUE=%.1f' % (i, record['heaters'].get(name, 0.)))
        self.top = record['gcode']['last_position'][2] + record['above']
        self.resuming = True

    def _restore_settings(self, record):
        lines = ['SET_VELOCITY_LIMIT VELOCITY=%.3f ACCEL=%.3f'
                 ' SQUARE_CORNER_VELOCITY=%.3f MINIMUM_CRUISE_RATIO=%.3f'
                 % tuple(record['limits'])]
        for name, (advance, smooth) in record['pressure_advance'].items():
            if advance is not None:
                lines.append('SET_PRESSURE_ADVANCE EXTRUDER=%s ADVANCE=%.6f'
                             ' SMOOTH_TIME=%.6f' % (name, advance, smooth))
        for name, speed in record['fans'].items():
            lines.append('SET_FAN_SPEED FAN=%s SPEED=%.3f' % (name, speed))
        self._run(*lines)

    cmd_RECOVER_PRINT_DISCARD_help = "Forget the interrupted print"

    def cmd_RECOVER_PRINT_DISCARD(self, gcmd):
        if self._status('print_stats').get('state') in ('printing', 'paused'):
            raise gcmd.error("A print is running. CANCEL_PRINT ends it")
        self._close_prompt()
        touching = self.touching
        if touching:
            self._raise(self._clearance(self.record))
            self.move.reset_last_position()
        self._forget()
        if touching and self._object('gcode_macro ' + self.cancel_macro):
            self._run(self.cancel_macro)
        gcmd.respond_info("The interrupted print is forgotten")


def type_of_mesh(bed_mesh):
    """bed_mesh's own ZMesh, from the module Klipper loaded it as."""
    import importlib
    return importlib.import_module(type(bed_mesh).__module__).ZMesh


def load_config(config):
    return FFRecovery(config)
