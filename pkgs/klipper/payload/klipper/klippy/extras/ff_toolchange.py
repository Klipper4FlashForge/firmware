# Native toolchange for the FlashForge Creator 5 Pro.
#
# A faithful port of firmwareExe's own sequences, recovered from the binary:
#   CommMgr::doGrabExtruderLatest    @ 0x7a8190
#   CommMgr::doReleaseExtruderLatest @ 0x7aa394
# See docs/notes/30-toolchange.md.
#
# A Python extra rather than gcode_macros because the original is a polling
# state machine: it waits for sensors, retries, and energises the lock motor
# only once the grab sensor reads active.
#
# It deliberately does NOT reimplement current supervision -- the app only
# logs motor_value and always decides on switch state, and E0145 "Lock motor
# current abnormal" is raised Klipper/MCU-side. Driving the same MOTOR_*
# macros inherits that unchanged.

import contextlib
import logging
import math

EXTRUDER_COUNT = 4

# Timings and retry counts, straight from doGrabExtruderLatest and
# doReleaseExtruderLatest. The app's waits are "N tries x usleep(50000)";
# expressed here as wall-clock deadlines, because reactor.pause can return
# later than asked and counting iterations would understate the wait.
POLL_INTERVAL = 0.050       # usleep(50000)
BACKOFF_WAIT = 0.100        # usleep(100000)
LOCATION_TIMEOUT = 20 * POLL_INTERVAL   # dock prechecks, 0x14 tries
SEAT_TIMEOUT = 20 * POLL_INTERVAL       # sensor gates inside an attempt
VERIFY_TIMEOUT = 20 * POLL_INTERVAL     # post-sequence verification
GRAB_ATTEMPTS = 3
RELEASE_ATTEMPTS = 3
RELEASE_RETRIES = 3         # MOTOR_RELEASE sends per attempt (fail on 3rd)
RELEASE_STAGE_BACKOFF = 10.0    # release staging "G1 X<dock-10>" (@0xdb6af8)
CORRIDOR_MARGIN = 2.0           # mm: a return this close to x_safe, or past
                                # it, is "out there" (restore_via_corridor)
PULLBACK_FEED = 4800            # grab pullback's literal " F4800" (@0xdb4d40)

# Firmware error codes. Per-tool families report E<base + tool>; both grab
# and release map through the LANG_SRC table built at 0x689838.
ERR_NOT_IN_DOCK_BASE = 127      # E0127+t  tool not detected in its dock (grab)
ERR_GRAB_VERIFY_BASE = 51       # E0051+t  pickup could not be verified
ERR_ALREADY_IN_DOCK_BASE = 131  # E0131+t  release precheck: dock not empty
ERR_RELEASE_FAILED_BASE = 135   # E0135+t  unlock endstop never triggered
ERR_RELEASE_STATE = 144         # E0144    state error after release verify


# Everything per-unit lives in Klipper's own config:
#   [ff_tool <n>]    dock_x/dock_y <- FF_IMPORT_FIRMWARE_CONFIG
#                    z_adjust      <- TOOL_Z_ADJUST
#                    nozzle_x/y/z  <- TOOL_CALIBRATE_TOOL_OFFSET
#   [ff_tool_offset] station_x/y/z <- TOOL_LOCATE_SENSOR
#   [ff_toolchange]  feeds, x_correction, temp_offset, staging positions
# all via SAVE_CONFIG. firmwareExe's JSON is never read at runtime;
# ff_legacy.py's FF_IMPORT_FIRMWARE_CONFIG copies the factory numbers in once.


# klipper-toolchanger-shaped status surface. UIs with native tool-changer
# support discover one by object NAME in objects/list: `toolchanger` plus one
# `tool <name>` per tool. Those names are registered as read-only views over
# this module and the [ff_tool n] sections, with the commands such UIs send
# (SELECT_TOOL, UNSELECT_TOOL).
#
# HelixScreen subscribes (src/api/moonraker_discovery_sequence.cpp):
#   toolchanger : status (ready|changing|error|uninitialized), tool_number,
#                 tool_numbers[, tool_names, tool]
#   tool T<n>   : active, mounted, extruder, fan, gcode_x/y/z_offset,
#                 detect_state

class _ToolchangerView:
    def __init__(self, toolchanger):
        self.toolchanger = toolchanger

    def get_status(self, eventtime):
        own = self.toolchanger.get_status(eventtime)
        mounted = own['current_tool']
        if self.toolchanger.changing:
            status = 'changing'
        elif not own['state_ok']:
            status = 'error'
        else:
            status = 'ready'
        # Upstream separates the COMMANDED tool from the one the hardware
        # reports. We keep no commanded state -- every answer is derived from
        # the dock and grab sensors -- so the two are the same by
        # construction, and both are reported for UIs that read only one.
        name = 'T%d' % mounted if mounted >= 0 else None
        return {'name': 'toolchanger',
                'status': status,
                'tool_number': mounted,
                'tool_numbers': list(range(EXTRUDER_COUNT)),
                'tool_names': ['T%d' % i for i in range(EXTRUDER_COUNT)],
                'tool': name,
                'detected_tool': name,
                'detected_tool_number': mounted,
                'has_detection': True,
                'state_reason': own['state_reason'],
                # The print-scoped Z the tool frame is carrying on top of
                # the tool's own offsets (TOOLCHANGE_SET_PRINT_OFFSET).
                # Global to the job, so it lives here and not on a tool.
                'print_z_offset': self.toolchanger.job_z,
                'frame_applied': self.toolchanger.gcode_transform.tool,
                'print_offset_ready': own['print_offset_ready']}


class _ToolView:
    def __init__(self, toolchanger, index):
        self.toolchanger = toolchanger
        self.index = index

    def get_status(self, eventtime):
        toolchanger = self.toolchanger
        mounted = toolchanger.get_status(eventtime)['current_tool']
        tool = toolchanger.tools[self.index]
        # klipper-toolchanger's detect_state: is THIS tool seen on the
        # carriage -- our per-tool grab sensor. 'unavailable' if unreadable.
        # 'mounted' is upstream's spelling of present (DETECT_PRESENT).
        try:
            detect = ('mounted'
                      if toolchanger._sensor(
                          toolchanger.grab_sensors[self.index], eventtime)
                      else 'absent')
        except (FFToolchangeError, IndexError):
            detect = 'unavailable'
        return {'tool_number': self.index,
                'name': 'T%d' % self.index,
                'toolchanger': 'toolchanger',
                'active': mounted == self.index,
                'mounted': mounted == self.index,
                'detect_state': detect,
                'extruder': tool.extruder_name,
                # In Klipper the extruder object IS its heater, and this
                # machine has no separate [extruder_stepper] sections, so
                # upstream's third name has nothing to point at.
                'heater': tool.extruder_name,
                'extruder_stepper': None,
                'fan': toolchanger.part_fan,
                # What the per-tool frame applies while this tool is
                # mounted (upstream's names). Derived, not stored: X/Y are
                # differences against the base tool, Z is absolute and
                # already carries z_adjust -- see _derive_offsets.
                'gcode_x_offset': toolchanger.offset_x[self.index],
                'gcode_y_offset': toolchanger.offset_y[self.index],
                'gcode_z_offset': toolchanger.offset_z[self.index],
                'calibrated': tool.calibrated()}


# AFC (anvil-afc, ff-afc.cfg) asks each [AFC_extruder] whether its head is on
# the carriage. That answer decides which lane AFC calls current, and so
# whether a T<n> grabs anything at all: with no answer AFC treats every head
# as mounted, and a T0 after a park reads "already loaded" and grabs nothing.
# Of the two ways AFC asks, the klipper-toolchanger one imports that project's
# module; the other looks up `park_detector <name>` and calls
# get_park_detector_status(), which is all this view is. No get_status, so it
# stays out of objects/list and no UI shows a second copy of `tool T<n>`.
class _ParkDetectorView:
    def __init__(self, toolchanger, index):
        self.toolchanger = toolchanger
        self.index = index

    def get_park_detector_status(self):
        eventtime = self.toolchanger.reactor.monotonic()
        mounted = self.toolchanger.get_status(eventtime)['current_tool']
        return {'state': 'ACTIVATE' if mounted == self.index
                else 'DEACTIVATE'}


class _ToolTransform:
    """Per-tool XYZ, applied BELOW Klipper's own G-code offset.

    A move transform sits between gcode_move and the toolhead: move() adds
    the mounted tool's offsets on the way down, get_position() takes them
    off on the way back, so G-code coordinates stay tool-independent and
    M114 keeps reporting the frame the file is written in. Selecting a tool
    is then one assignment plus reset_last_position() -- no motion, no
    SET_GCODE_OFFSET, nothing to remember.

    That separation is the point. Klipper's homing_origin is ONE number per
    axis; folding the tool term into it meant carrying a shadow copy of
    which part was ours (_z_tool_term) so that a grab could subtract the old
    and add the new, and it meant SET_GCODE_OFFSET Z=0 -- which the
    end/cancel block issues, and which is the natural thing for anyone to
    type -- wiped the tool's ~3.2 mm nozzle-to-station gap along with the
    babystep. Below the offset, homing_origin is what its name and every UI
    label already claim it is: the operator's own number, global to all
    tools.

    The tool INDEX is stored rather than the offsets, so refresh_offsets()
    reaches the live frame on its own -- which is what lets a per-tool Z
    tune apply mid-print without a config write.

    Z also carries job_z, the print-scoped term of
    TOOLCHANGE_SET_PRINT_OFFSET (thermal expansion, hot bed, first layer).
    It is global to all tools, but it is not the operator's number and must
    not share a slot with it: END_PRINT clearing the job term used to clear
    the babystep with it, since SET_GCODE_OFFSET Z=0 cannot tell the two
    apart. tool is None -- a bare carriage, or a suspended frame -- means
    raw machine coordinates, job term included: dock moves and the offset
    calibration both address the machine, not the print.
    """

    def __init__(self, toolchange):
        self.toolchange = toolchange
        self.next_transform = None
        self.tool = None

    def _offsets(self):
        tool = self.tool
        if tool is None:
            return None
        return (self.toolchange.offset_x[tool],
                self.toolchange.offset_y[tool],
                self.toolchange.offset_z[tool] + self.toolchange.job_z)

    def move(self, newpos, speed):
        assert self.next_transform is not None
        offsets = self._offsets()
        target = list(newpos)
        if offsets is not None:
            target[:3] = [newpos[i] + offsets[i] for i in range(3)]
        afc = self.toolchange.printer.lookup_object('AFC', None)
        if afc is not None and str(afc.current_state) == 'Restoring':
            current = list(self.next_transform.get_position())
            safe_x = self.toolchange.x_safe
            if abs(target[1] - current[1]) > 1e-6 and max(current[0], target[0]) > safe_x:
                # AFC restores a nozzle position through this transform.
                # Route in machine XY after applying the incoming tool's
                # offsets. Y travel must stay clear of the occupied docks.
                if current[0] > safe_x:
                    current[0] = safe_x
                    self.next_transform.move(list(current), speed)
                if target[0] > safe_x:
                    current[1] = target[1]
                    self.next_transform.move(list(current), speed)
                # If the destination is inside the corridor, the remaining
                # diagonal is clear; otherwise this final move changes X only.
        return self.next_transform.move(target, speed)

    def get_position(self):
        assert self.next_transform is not None
        base = self.next_transform.get_position()
        offsets = self._offsets()
        if offsets is None:
            return base
        return [base[0] - offsets[0], base[1] - offsets[1],
                base[2] - offsets[2]] + list(base[3:])


class FFToolchangeError(Exception):
    """A toolchange step failed or the sensors report an unusable state."""


def _macro_configured(config, name):
    """Is there a [gcode_macro <name>]? Klipper registers a macro under
    name.upper(), so a section written in any case claims the command."""
    for section in config.get_prefix_sections('gcode_macro '):
        words = section.get_name().split(None, 1)
        if len(words) == 2 and words[1].upper() == name.upper():
            return True
    return False


class FFToolchange:
    # N4S4 additions (prime-tower awareness, per-pickup retract, plate and
    # material Z, shared stepper, statistics). __init__ sets the real values.
    # These class-level defaults keep a bare FFToolchange.__new__() object --
    # what the unit tests build -- on the plain behaviour, so none of the
    # additions can change a tool change that does not use them.
    prime_tower_geometry = None
    purge_pickup_armed = False
    job_tool_mask = 0
    purge_retract = None
    purge_retract_dwell_ms = 0
    tower_repeat_retract = 0.
    no_tower_prime_macro = ''
    protect_every_change = False
    restore_via_corridor = False
    flush_steps_before_wait = False
    shared_stepper = False
    print_base_z = 0.
    plate_z = 0.
    material_z = 0.
    _dock_retract = None
    _stats = None

    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object('gcode')
        self.name = config.get_name()

        # Per-tool sections. load_object() resolves them regardless of the
        # order they appear in printer.cfg.
        self.tools = []
        for i in range(EXTRUDER_COUNT):
            try:
                self.tools.append(
                    self.printer.load_object(config, 'ff_tool %d' % i))
            except Exception:
                raise config.error(
                    "%s: section [ff_tool %d] is required (an empty"
                    " section is enough; FF_IMPORT_FIRMWARE_CONFIG fills"
                    " in dock and nozzle data)" % (self.name, i))
        # testConfig()+8 grabOffset in the app.
        self.x_correction = config.getfloat('x_correction', 0.0)
        # degC-to-mm thermal term of the print-start Z offset
        # ((nozzle_temp - 120) * temp_offset); testConfig()+0xc in the app.
        self.temp_offset = config.getfloat('temp_offset', 0.00045)

        # Per-tool G-code offsets -- differences against a base tool, exactly
        # as CommMgr::setGrabGcodeOffsetMgr computes them. See _derive_offsets
        # and docs/notes/40-offsets.md.
        self.offset_base = config.getint('offset_base', 0,
                                         minval=0, maxval=EXTRUDER_COUNT - 1)
        self.offset_x = [0.0] * EXTRUDER_COUNT
        self.offset_y = [0.0] * EXTRUDER_COUNT
        self.offset_z = [0.0] * EXTRUDER_COUNT
        # Per-tool XYZ, below Klipper's own G-code offset. Built BEFORE the
        # first refresh_offsets(), which reads the transform to decide whether
        # gcode_move's position cache needs invalidating; a transform created
        # later raised AttributeError at config parse on every calibrated
        # machine. Only INSTALLED at connect -- see _handle_connect.
        self.gcode_transform = _ToolTransform(self)
        # Print-scoped Z, the job terms of TOOLCHANGE_SET_PRINT_OFFSET.
        # Its own slot rather than a share of homing_origin, so that
        # clearing one does not silently clear the other. It is the sum of
        # three independent components -- the app's temperature/bed/layer
        # base, a build-plate term and the active filament's term -- so
        # tuning one never overwrites another, tool calibration or the
        # operator's babystep. job_z is what the move transform consumes.
        self.print_base_z = 0.0
        self.plate_z = 0.0
        self.material_z = 0.0
        self.job_z = 0.0
        self.refresh_offsets()
        # True while a SELECT_TOOL or park sequence is running (reported as
        # toolchanger.status = 'changing').
        self.changing = False
        # Reported as every tool's `fan`: the part-cooling fan is shared on
        # this machine (fanM106 via M106 P1); heat_fan / heat_fan1..3 are the
        # hotend fans.
        self.part_fan = config.get('part_fan', 'fan_generic fanM106')
        for oname, view in [('toolchanger', _ToolchangerView(self))] + [
                ('tool T%d' % i, _ToolView(self, i))
                for i in range(EXTRUDER_COUNT)] + [
                ('park_detector T%d' % i, _ParkDetectorView(self, i))
                for i in range(EXTRUDER_COUNT)]:
            if self.printer.lookup_object(oname, None) is not None:
                raise config.error(
                    "%s: Klipper object '%s' already exists (real"
                    " klipper-toolchanger installed?)" % (self.name, oname))
            self.printer.add_object(oname, view)
        # The clear corridor: Y travel only at X <= x_safe, where the
        # carriage cannot reach the parked tools. The app's constant.
        self.x_safe = config.getfloat('x_safe', 250.0)

        # Travel: feed (mm/min) and accel for every toolchange move outside
        # the dock contact span. 36000 is this printer's max_velocity.
        self.fast_feed = config.getint('fast_feed', 36000, minval=1)
        self.accel_move = config.getint('accel_move', 8640)
        # Toolchange-only travel limits, put back when the sequence ends:
        # a 90-degree turn at 20 mm/s instead of the printing 9, and short
        # legs allowed to reach full speed (a printing ratio caps them).
        self.corner_velocity = config.getfloat('corner_velocity', 20.,
                                               above=0.)
        self.minimum_cruise_ratio = config.getfloat(
            'minimum_cruise_ratio', 0., minval=0., below=1.)
        # The turn into a dock lane is a quarter arc this big, kept on the
        # bed side of x_safe. 0 makes it a corner.
        self.corner_radius = config.getfloat('corner_radius', 20., minval=0.)
        # File-output simulator may inject an overlap experiment controller.
        # Production has no concurrent endstop backend and stays synchronous.
        self.release_overlap = None
        # The dock contact span, D - depth - margin .. D: the rubber is
        # 3-5 mm from the rest position. Seating crosses it at contact_speed
        # and brakes at contact_accel from ease_distance out; a picked tool
        # leaves it at withdrawal_speed. Everything else is travel.
        self.contact_depth = config.getfloat('contact_depth', 2.5, above=0.)
        self.contact_margin = config.getfloat('contact_margin', 2.5, above=0.)
        self.contact_speed = config.getfloat('contact_speed', 20., above=0.)
        self.withdrawal_speed = config.getfloat('withdrawal_speed', 20., above=0.,
                                                maxval=self.contact_speed)
        self.contact_accel = config.getfloat('contact_accel', 50., above=0.)
        self.ease_distance = config.getfloat(
            'ease_distance', 5., above=0.,
            maxval=self.contact_depth + self.contact_margin)
        # Post-sequence accel. The app hardcodes 20000; unset, we restore the
        # limit that was live when the sequence started (a user with a lower
        # [printer] max_accel must not come out of a toolchange faster).
        self.accel_restore = config.getint('accel_restore', None)

        # klipper-toolchanger's RESTORE_AXIS. Empty means restore nothing,
        # which is what this machine did before the parameter existed: a stock
        # file's start block places the toolhead itself.
        self.restore_axis = self._parse_axes(
            config.get('restore_axis', ''), config.error, 'restore_axis')
        self.restore_feed = config.getint('restore_feed', 9000, minval=1)
        # Protection for the trip back to the restored X/Y after a real
        # change, used only when restore_axis names X or Y. The old tool is
        # raised restore_z_hop before it crosses the part to its dock; the
        # new tool, still seated in its dock, retracts restore_retract of
        # filament before it is pulled out so a hot nozzle does not drag an
        # ooze string; and it travels at the raised Z, descends, then
        # unretracts restore_unretract at the target. Raising and retracting
        # are separate switches. All default to zero, which leaves the
        # change exactly as it was.
        self.restore_z_hop = config.getfloat('restore_z_hop', 0., minval=0.)
        self.restore_z_feed = config.getint('restore_z_feed', 1200, minval=1)
        self.restore_retract = config.getfloat(
            'restore_retract', 0., minval=0.)
        self.restore_retract_feed = config.getint(
            'restore_retract_feed', 1800, minval=1)
        # Less than the retract is deliberate: the slicer's own extrusion
        # fills the rest while moving, instead of a blob from a stationary
        # prime at the target.
        self.restore_unretract = config.getfloat(
            'restore_unretract', self.restore_retract, minval=0.,
            maxval=self.restore_retract)
        self.restore_unretract_feed = config.getint(
            'restore_unretract_feed', self.restore_retract_feed, minval=1)
        # N4S4: a pickup that is known to be followed by a purge can retract
        # more than the ordinary restore_retract without risking a missing
        # first extrusion. Used only for a pickup armed with
        # TOOLCHANGE_PREPARE_PICKUP and, once the job's prime tower is
        # registered (TOOLCHANGE_SET_PRIME_TOWER), for a tool's first pickup
        # of the job. A zero dwell adds no pause.
        self.purge_retract = config.getfloat(
            'purge_retract', self.restore_retract, minval=0.)
        self.purge_retract_dwell_ms = config.getint(
            'purge_retract_dwell_ms', 0, minval=0)
        # N4S4: once the prime tower is registered, a tool that was already
        # used in this job was retracted by the slicer when it parked it.
        # Adding the dock retract on top stacks a pressure deficit, so repeat
        # pickups retract this much instead (zero as shipped).
        self.tower_repeat_retract = config.getfloat(
            'tower_repeat_retract', 0., minval=0.)
        # N4S4: a macro the change runs right after a pickup that has no
        # prime tower to return to. Setting it also turns on the no-tower
        # rule: without a registered tower such a change does not return to
        # the model, it leaves the tool raised for the macro's prime.
        self.no_tower_prime_macro = config.get(
            'no_tower_prime_macro', '').strip()
        # N4S4: the original protects a change (hop before the old tool
        # crosses to its dock, retract in the new tool's dock) only when it
        # restores X or Y. With this on, a change that restores nothing is
        # protected too: the pickups of the cleaning macros, which pass an
        # empty RESTORE_AXIS, and a bare T<n> when restore_axis is empty. The
        # tool then stays raised and retracted for whatever travel follows.
        self.protect_every_change = config.getboolean(
            'protect_every_change', False)
        # N4S4: the docks stand right of x_safe, tool after tool along Y. The
        # return after a change is one straight move, so to a point out there
        # (the purge chute, the wipe pad) it cuts diagonally across the docked
        # tools with the new tool on the carriage. With this on, a return to
        # a point beyond x_safe goes along the safe column first (Y), then
        # out (X), the way the dock moves themselves travel.
        self.restore_via_corridor = config.getboolean(
            'restore_via_corridor', False)
        # N4S4: Klipper hands the MCU the last stretch of a move (the part that
        # starts within about 50 ms of its end: the braking) only when a later
        # flush comes, and while the queue is draining that flush is a timer
        # that fires 0.2 s before the steps are due. A host stall of that
        # length at that moment leaves the stepper without its last steps and
        # the MCU shuts down with "Timer too close". The wait that every dock
        # step ends with can ask for that flush at once, so that all of the
        # motion is on the MCU before the host starts waiting. It costs no
        # time: the wait is as long as it was.
        self.flush_steps_before_wait = config.getboolean(
            'flush_steps_before_wait', False)
        # In-dock retract, for a change AFC is going to move back from. The
        # new head, locked but still seated in its dock, pulls back
        # dock_retract of filament before it is drawn out, so a hot nozzle
        # does not drag an ooze string across the print; once AFC has put it
        # back over the print (its restore_pos), dock_unretract of it is
        # given back. Less than the retract is deliberate: the slicer's own
        # extrusion fills the rest while moving, instead of a blob from a
        # stationary prime. Both zero, as shipped, changes nothing. The
        # Z-hop that went with these before AFC is AFC's own [AFC] z_hop.
        self.dock_retract = config.getfloat('dock_retract', 0., minval=0.)
        self.dock_retract_feed = config.getint(
            'dock_retract_feed', 1800, minval=1)
        self.dock_unretract = config.getfloat(
            'dock_unretract', self.dock_retract, minval=0.,
            maxval=self.dock_retract)
        self.dock_unretract_feed = config.getint(
            'dock_unretract_feed', self.dock_retract_feed, minval=1)
        # Filament retracted in the dock and still owed back.
        self.pending_unretract = 0.

        # Sensor names.
        #  position buttons: one per tool, PRESSED == that tool is docked.
        #  grab buttons: OR'd == something is grabbed. VERIFY THIS SET ON
        #    HARDWARE with TOOLCHANGE_STATUS -- the bit packing of
        #    ExtruderGrabInfo was not fully pinned down from the decompile.
        self.dock_sensors = config.get(
            'dock_sensors',
            'extruder_pos1, extruder_pos2, extruder_pos3, extruder_pos4')
        self.dock_sensors = [s.strip() for s in self.dock_sensors.split(',')]
        if len(self.dock_sensors) != EXTRUDER_COUNT:
            raise config.error("%s: dock_sensors needs %d names"
                               % (self.name, EXTRUDER_COUNT))
        self.grab_sensors = [s.strip() for s in config.get(
            'grab_sensors',
            'extruder_grab1, extruder_grab2, extruder_grab3, extruder_grab4'
        ).split(',') if s.strip()]
        if not self.grab_sensors:
            raise config.error("%s: grab_sensors needs at least one name"
                               % self.name)
        self.grab_macro = config.get('grab_macro', 'MOTOR_GRAB')
        self.grab2_macro = config.get('grab2_macro', 'MOTOR_GRAB2')
        self.release_macro = config.get('release_macro', 'MOTOR_RELEASE')
        self.stop_macro = config.get('stop_macro', 'MOTOR_STOP')
        # firmwareExe auto-homes in doGrabExtruderLatest when not homed, but
        # there the user is standing at the touchscreen. A remote T<n> that
        # silently starts G28 can crash into whatever is on the bed, so the
        # default here is to abort and let the user home deliberately.
        self.auto_home = config.getboolean('auto_home', False)

        # Clog sensors. firmwareExe keeps only the MOUNTED tool's
        # filament_motion_sensor enabled; so does this, arming it on every
        # grab and disarming everything on release. What a clog DOES is the
        # sensors' runout_gcode (ff-runout.cfg: _FF_RUNOUT). Names are
        # <prefix><tool>; an empty prefix turns clog detection off. The
        # presence switches (fd_ex*) are not ours: AFC reads their pins and
        # owns runout (ff-afc.cfg).
        self.runout_motion_prefix = config.get('runout_motion_prefix',
                                               'fm_ex').strip()
        self.runout_motion = []     # full object names, resolved at connect
        self.armed_tool = -1
        # N4S4: set once per sliced job by TOOLCHANGE_SET_PRIME_TOWER (from
        # DEFINE_PRIME_TOWER_OBJECT). It lets a bare T<n> tell "already on the
        # tower" from "over the model, then travel to the tower" without
        # looking ahead in the file.
        self.prime_tower_geometry = None
        # N4S4: one-shot hint for a pickup that is followed by a purge line,
        # set by TOOLCHANGE_PREPARE_PICKUP.
        self.purge_pickup_armed = False
        # N4S4: tools selected since TOOLCHANGE_BEGIN_JOB, a bit per tool, so
        # a prime-tower job can tell a first hot pickup from a tool whose
        # previous unload already left it retracted in the dock.
        self.job_tool_mask = 0
        # N4S4: the Creator 5's four extruders share one stepper. [ff_extruder]
        # keeps a single stepper object, so each pickup has to connect it to
        # the picked tool's motion queue. Without [ff_extruder] every
        # [extruderN] owns its stepper and nothing is synced.
        self.shared_stepper = config.has_section('ff_extruder')

        self.gcode.register_command(
            'TOOLCHANGE', self.cmd_TOOLCHANGE, desc=self.cmd_TOOLCHANGE_help)
        for i in range(EXTRUDER_COUNT):
            self.gcode.register_command(
                'T%d' % i, self._make_tn(i), desc="Select tool %d" % i)
        # N4S4: a [gcode_macro TOOLCHANGE_STATUS] wrapper makes the status a
        # Mainsail button, and Klipper refuses a macro named like a command
        # that is already registered. FF_TOOLCHANGE_STATUS is always there;
        # the plain name is registered unless such a macro is configured.
        # No T<n>: AFC owns T0..T3 (ff-afc.cfg) and resolves each through its
        # lane map to a SELECT_TOOL, which is the physical-number entry point.
        self.gcode.register_command(
            'FF_TOOLCHANGE_STATUS', self.cmd_TOOLCHANGE_STATUS,
            desc=self.cmd_TOOLCHANGE_STATUS_help)
        if not _macro_configured(config, 'TOOLCHANGE_STATUS'):
            self.gcode.register_command(
                'TOOLCHANGE_STATUS', self.cmd_TOOLCHANGE_STATUS,
                desc=self.cmd_TOOLCHANGE_STATUS_help)
        self.gcode.register_command(
            'TOOLCHANGE_PARK', self.cmd_TOOLCHANGE_PARK,
            desc=self.cmd_TOOLCHANGE_PARK_help)
        self.gcode.register_command(
            'TOOLCHANGE_SET_PRINT_OFFSET', self.cmd_TOOLCHANGE_SET_PRINT_OFFSET,
            desc=self.cmd_TOOLCHANGE_SET_PRINT_OFFSET_help)
        self.gcode.register_command(
            'TOOLCHANGE_SET_MATERIAL_OFFSET',
            self.cmd_TOOLCHANGE_SET_MATERIAL_OFFSET,
            desc=self.cmd_TOOLCHANGE_SET_MATERIAL_OFFSET_help)
        self.gcode.register_command(
            'TOOLCHANGE_SET_PRIME_TOWER',
            self.cmd_TOOLCHANGE_SET_PRIME_TOWER,
            desc=self.cmd_TOOLCHANGE_SET_PRIME_TOWER_help)
        self.gcode.register_command(
            'TOOLCHANGE_PREPARE_PICKUP',
            self.cmd_TOOLCHANGE_PREPARE_PICKUP,
            desc=self.cmd_TOOLCHANGE_PREPARE_PICKUP_help)
        self.gcode.register_command(
            'TOOLCHANGE_BEGIN_JOB', self.cmd_TOOLCHANGE_BEGIN_JOB,
            desc=self.cmd_TOOLCHANGE_BEGIN_JOB_help)
        self.gcode.register_command(
            'TOOL_Z_ADJUST', self.cmd_TOOL_Z_ADJUST,
            desc=self.cmd_TOOL_Z_ADJUST_help)
        # klipper-toolchanger's names for the two things AFC and HelixScreen
        # send: grab a head, dock the mounted one.
        self.gcode.register_command(
            'SELECT_TOOL', self.cmd_SELECT_TOOL, desc=self.cmd_SELECT_TOOL_help)
        self.gcode.register_command(
            'UNSELECT_TOOL', self.cmd_UNSELECT_TOOL,
            desc=self.cmd_UNSELECT_TOOL_help)
        self.gcode.register_command(
            'FF_RUNOUT_ARM', self.cmd_FF_RUNOUT_ARM,
            desc=self.cmd_FF_RUNOUT_ARM_help)
        self.gcode.register_command(
            'FF_RUNOUT_DISARM', self.cmd_FF_RUNOUT_DISARM,
            desc=self.cmd_FF_RUNOUT_DISARM_help)

        self.printer.register_event_handler('klippy:connect',
                                            self._handle_connect)
        self.printer.register_event_handler('klippy:ready',
                                            self._handle_ready)

    def _derive_offsets(self, base):
        """Per-tool G-code offsets.

            X = nozzle_x[tool] - nozzle_x[base]
            Y = nozzle_y[tool] - nozzle_y[base]
            Z = z_adjust[tool] + (nozzle_z[tool] - station_z)

        X/Y are DIFFERENCES against a base tool (T0 by default), as
        CommMgr::setGrabGcodeOffsetMgr @0x77f1dc computes them. Z is
        ABSOLUTE: nozzle_z - station_z is this tool's nozzle-to-eddy-trigger
        gap (~3.2 mm), the raw-eddy-frame-to-bed-frame conversion the app
        only applies at print start (setZOffsetWhenPrint). Applying it on
        every grab instead means Z=0 is the bed plane whenever a tool is
        mounted, so a manual move after T<n> cannot drive the nozzle into
        the plate. The print-only terms (thermal, bed, thin layer) are
        added by TOOLCHANGE_SET_PRINT_OFFSET on top.

        nozzle_* are the station-bore centre measured with each tool's
        nozzle ([ff_tool n], written by TOOL_CALIBRATE_TOOL_OFFSET);
        z_adjust is the user's per-tool Z tune (the app's zoffset.json).

        Without station_z (TOOL_LOCATE_SENSOR) Z falls back to the app's
        relative form, nozzle_z[tool] - nozzle_z[base]. A tool without a
        calibration contributes no MEASURED offset -- X and Y are zero, and Z
        is that tool's z_adjust, which is not zero if one was ever set. Such
        tools are listed by TOOLCHANGE_STATUS / warned about at ready. If the BASE tool is
        uncalibrated X/Y are zero for every tool, since nothing can be
        measured against it.
        """
        tools = self.tools
        z_station = self._station_z()
        base_ok = tools[base].calibrated()
        base_x, base_y, base_z = (tools[base].nozzle if base_ok
                                  else (0.0, 0.0, 0.0))
        x_offsets, y_offsets, z_offsets = [], [], []
        for tool in tools:
            if tool.calibrated() and base_ok:
                x_offsets.append(tool.nozzle[0] - base_x)
                y_offsets.append(tool.nozzle[1] - base_y)
            else:
                x_offsets.append(0.0)
                y_offsets.append(0.0)
            if tool.calibrated() and z_station is not None:
                z_offsets.append(tool.z_adjust + (tool.nozzle[2] - z_station))
            elif tool.calibrated() and base_ok:
                z_offsets.append(tool.z_adjust + (tool.nozzle[2] - base_z))
            else:
                z_offsets.append(tool.z_adjust)
        return x_offsets, y_offsets, z_offsets

    def refresh_offsets(self, gcmd=None):
        """Re-derive after a calibration changed an [ff_tool] live."""
        derived_x, derived_y, derived_z = self._derive_offsets(
            self.offset_base)
        changed = ((derived_x, derived_y, derived_z)
                   != (self.offset_x, self.offset_y, self.offset_z))
        self.offset_x, self.offset_y, self.offset_z = (derived_x, derived_y,
                                                       derived_z)
        # The transform reads these lists live, so new numbers are already
        # in force -- but gcode_move's cached position is not, and a stale
        # cache is a silent jump on the next move.
        if changed:
            self._reset_gcode_position()
        if gcmd is not None:
            gcmd.respond_info("ff_toolchange: offsets %s"
                              % ("updated" if changed else "unchanged"))
        return changed

    def _handle_connect(self):
        """Validate every name we will later look up, all at once.

        A misspelled button, extruder or macro name would otherwise only
        surface mid-toolchange, with the carriage already at a dock."""
        # [ff_tool_offset] may be included after this section, so station_z
        # was not visible to the refresh_offsets() in __init__ -- re-derive
        # now that every object exists, or Z would stay in the relative form.
        self.refresh_offsets()
        # Insert the per-tool frame under gcode_move at connect, not config
        # time, so everything registering a transform in its own __init__
        # (bed_mesh, skew_correction) is already installed and ends up BELOW
        # us: the tool offset must shift X/Y before bed_mesh looks up the mesh
        # Z, or the correction is read off the wrong part of the bed.
        # force=True is silent, so the resulting chain is logged at ready.
        gcode_move = self.printer.lookup_object('gcode_move')
        self.gcode_transform.next_transform = gcode_move.set_move_transform(
            self.gcode_transform, force=True)
        missing = []

        for name in self.dock_sensors + self.grab_sensors:
            if self.printer.lookup_object(
                    'gcode_button %s' % name, None) is None:
                missing.append("gcode_button %s" % name)

        for tool in range(EXTRUDER_COUNT):
            extruder_name = self._extruder_name(tool)
            if self.printer.lookup_object(extruder_name, None) is None:
                missing.append(extruder_name)

        # gcode_macro objects keep the section name's casing, but the command
        # each registers is name.upper() (gcode_macro.py: alias = name.upper())
        # -- so compare case-insensitively against the registered macros.
        macros = set()
        for object_name, _obj in self.printer.lookup_objects(
                module='gcode_macro'):
            section_words = object_name.split(None, 1)
            if len(section_words) == 2:
                macros.add(section_words[1].upper())

        for macro_name in (self.grab_macro, self.grab2_macro,
                           self.release_macro, self.stop_macro,
                           self.no_tower_prime_macro):
            if not macro_name:
                continue
            command = macro_name.split()[0]
            if command.upper() not in macros:
                missing.append("gcode_macro %s" % command)

        # N4S4: [ff_stats] is optional; it only listens.
        self._stats = self.printer.lookup_object('ff_stats', None)

        self.runout_switch = self._resolve_runout_sensors(
            'filament_switch_sensor', self.runout_switch_prefix, missing)
        self.runout_motion = self._resolve_runout_sensors(
            'filament_motion_sensor', self.runout_motion_prefix, missing)

        if missing:
            raise self.printer.config_error(
                "%s: configured objects not found: %s"
                % (self.name, ", ".join(missing)))

    def _resolve_runout_sensors(self, module, prefix, missing):
        """[] when clog detection is off (empty prefix / no such sections);
        all four names when complete; a config error when only some exist."""
        if not prefix:
            return []
        names = ['%s %s%d' % (module, prefix, i)
                 for i in range(EXTRUDER_COUNT)]
        found = [n for n in names
                 if self.printer.lookup_object(n, None) is not None]
        if not found:
            logging.info("%s: no [%s %s*] sections -- runout arming off",
                         self.name, module, prefix)
            return []
        missing.extend(n for n in names if n not in found)
        return names

    def _log_transform_chain(self):
        """What actually ended up under gcode_move, in order.

        set_move_transform(force=True) is how every transform after the
        first registers, and it neither warns nor tells you where you
        landed. Ours has to sit ABOVE bed_mesh -- the tool offset shifts
        X/Y, and the mesh Z has to be looked up at the shifted point -- so
        the order is worth a line in the log rather than a quarter of a
        millimetre nobody can explain later."""
        chain, node = [], self.gcode_transform
        while node is not None and len(chain) < 8:
            chain.append(type(node).__name__)
            node = getattr(node, 'next_transform', None)
        logging.info("ff_toolchange: move transforms: %s", " -> ".join(chain))
        # bed_mesh and skew_correction install theirs at config time, so the
        # connect-time install above lands on top of them. Anything installing
        # at connect AFTER this would land on top of US instead, silently, and
        # the mesh Z would be read at the unshifted point. Cheap to check.
        for name in ('bed_mesh', 'skew_correction'):
            other = self.printer.lookup_object(name, None)
            if other is None or type(other).__name__ in chain:
                continue
            logging.warning("ff_toolchange: %s is NOT below the per-tool"
                            " frame (chain: %s)", name, " -> ".join(chain))
            self.gcode.respond_info(
                "ff_toolchange: WARNING: [%s] sits ABOVE the per-tool"
                " offsets, so it is applied to unshifted X/Y. Report this"
                " -- the transform order depends on module load order."
                % name)

    def _handle_ready(self):
        self._log_transform_chain()
        self._hook_afc_restore()
        # The frame after a restart is whatever is on the carriage: klippy
        # restarts do not drop a tool, and leaving the frame at None would
        # put Z=0 back at the eddy plane, ~3.2 mm into the plate.
        self.restore_tool_frame()
        # Mirror the sensors to whatever is on the carriage after a
        # restart (the app re-arms at print start only; arming outside a
        # print is harmless -- _FF_RUNOUT ignores it unless printing).
        tool, _reason = self._current_tool_or_none()
        if tool is None or tool < 0:
            self._disarm_runout()
        else:
            # No RESET here: the motion sensors' own klippy:ready handler
            # (which may run after ours) already starts them fresh.
            self._arm_runout(tool, reset=False)
        missing = self.uncalibrated_tools()
        if missing:
            self.gcode.respond_info(
                "ff_toolchange: WARNING: no nozzle calibration for %s --"
                " those tools get ZERO X/Y and only their z_adjust in Z."
                " Run TOOL_CALIBRATE_TOOL_OFFSET (or"
                " FF_IMPORT_FIRMWARE_CONFIG once)"
                " and SAVE_CONFIG." % ", ".join("T%d" % i for i in missing))

    def _run(self, script):
        self.gcode.run_script_from_command(script)

    def _stats_call(self, method, *args):
        """Report to [ff_stats] when it is configured. Statistics must never
        break a toolchange, so a failure there only reaches the log."""
        if self._stats is None:
            return None
        try:
            return getattr(self._stats, method)(*args)
        except Exception:
            logging.exception("ff_toolchange: ff_stats.%s failed", method)
            return None

    def _wait_moves(self):
        # Equivalent of the app's M400 before sampling sensors.
        toolhead = self.printer.lookup_object('toolhead')
        if self.flush_steps_before_wait:
            # N4S4: send the steps of the last 50 ms of motion now, not from
            # a timer 0.2 s before they are due (see the option).
            flush = getattr(toolhead, 'flush_step_generation', None)
            if flush is not None:
                flush()
        toolhead.wait_moves()

    def _sleep(self, seconds):
        self.reactor.pause(self.reactor.monotonic() + seconds)

    def _poll_until(self, check, timeout):
        """Wait for check() to go true, sampling every POLL_INTERVAL.

        Deadline-chained like heaters.py:358 rather than iteration-counted:
        reactor.pause() returns the ACTUAL wakeup time, which can be later
        than asked on a busy reactor, and an emergency shutdown must end the
        wait immediately instead of spinning it out. Returns the final
        check() result."""
        eventtime = self.reactor.monotonic()
        deadline = eventtime + timeout
        while eventtime < deadline:
            if self.printer.is_shutdown():
                raise FFToolchangeError(
                    "printer shut down while waiting for a toolchange sensor")
            if check():
                return True
            eventtime = self.reactor.pause(eventtime + POLL_INTERVAL)
        return bool(check())

    def _sensor(self, name, eventtime=None):
        # lookup_object is a plain dict hit (klippy.py:76); not worth caching.
        # _handle_connect has already verified every configured name exists.
        obj = self.printer.lookup_object('gcode_button %s' % name, None)
        if obj is None:
            raise FFToolchangeError(
                "gcode_button '%s' is not configured" % name)
        if eventtime is None:
            eventtime = self.reactor.monotonic()
        return obj.get_status(eventtime)['state'] == 'PRESSED'

    def _in_location(self, tool, eventtime=None):
        """CommMgr::checkInLocation -- is `tool` sitting in its dock?"""
        return self._sensor(self.dock_sensors[tool], eventtime)

    def _grab_sensor(self, eventtime=None):
        """CommMgr::getGrabSensorStatus -- is anything currently grabbed?"""
        return any(self._sensor(n, eventtime) for n in self.grab_sensors)

    # ---------------- clog sensor arming ----------------

    def _set_sensor_enabled(self, objname, enable):
        # The flag lives in RunoutHelper.sensor_enabled
        # (filament_switch_sensor.py); set it directly so this also works
        # from klippy:ready, with the gcode command as fallback.
        obj = self.printer.lookup_object(objname, None)
        helper = getattr(obj, 'runout_helper', None)
        if helper is not None and hasattr(helper, 'sensor_enabled'):
            helper.sensor_enabled = 1 if enable else 0
        elif obj is not None:
            self._run('SET_FILAMENT_SENSOR SENSOR=%s ENABLE=%d'
                      % (objname.split(None, 1)[1], 1 if enable else 0))

    def _reset_motion_sensor(self, objname):
        # The app's RESET_FILAMENT_SENSOR before ENABLE=1: move the runout
        # position ahead of the extruder so a sensor that sat disabled while
        # its extruder moved does not fire the moment it is enabled.
        obj = self.printer.lookup_object(objname, None)
        if obj is not None and hasattr(obj, '_update_filament_runout_pos'):
            obj._update_filament_runout_pos()
        elif obj is not None:
            self._run('RESET_FILAMENT_SENSOR SENSOR=%s'
                      % objname.split(None, 1)[1])

    def _arm_runout(self, tool, reset=True):
        """setFilamentWheelManager(tool, true): every sensor off, then
        only the mounted tool's on, reset first."""
        if tool < 0 or tool >= EXTRUDER_COUNT:
            self._disarm_runout()
            return
        for i, name in enumerate(self.runout_motion):
            if i != tool:
                self._set_sensor_enabled(name, False)
        if self.runout_motion:
            if reset:
                self._reset_motion_sensor(self.runout_motion[tool])
            self._set_sensor_enabled(self.runout_motion[tool], True)
        self.armed_tool = tool

    def _disarm_runout(self):
        """setFilamentWheelManager(_, false): everything off."""
        for name in self.runout_motion:
            self._set_sensor_enabled(name, False)
        self.armed_tool = -1

    def _armed_sensors(self):
        if self.armed_tool < 0 or not self.runout_motion:
            return []
        return [self.runout_motion[self.armed_tool]]

    # ---------------- which tool is mounted ----------------
    #
    # Derived from the dock sensors every time it is needed; nothing is stored.
    #
    # firmwareExe cannot do this: getGrabSensorStatus ignores its `tool`
    # argument and returns a bare "something is held", so the app keeps an
    # imperative index (now_extruder) set on grab and reset on release and on
    # every home, read in ~30 places as the truth. Our extruder_pos1..4 are
    # per-tool and carry that identity directly -- the mounted tool is the one
    # whose dock is empty -- so nothing can go stale after a touchscreen
    # print, a power cut mid-change, or a manual swap.
    #
    # Anything the sensors cannot explain raises rather than guessing. Guessing
    # wrong means driving to another tool's dock and dropping the tool
    # actually being carried into it.

    def _derive_current_tool(self, eventtime=None):
        """Return (tool, reason); tool is -1 for 'nothing on the carriage'.

        Raises FFToolchangeError on any state the sensors cannot explain."""
        absent = [i for i in range(EXTRUDER_COUNT)
                  if not self._in_location(i, eventtime)]
        grabbed = self._grab_sensor(eventtime)
        names = ",".join("T%d" % i for i in absent)

        if grabbed and not absent:
            raise FFToolchangeError(
                "sensor state is impossible: a tool is grabbed but all %d "
                "tools are in their docks. Either a switch is faulty (check "
                "with TOOLCHANGE_STATUS) or the carriage is physically mated "
                "with a docked tool -- e.g. after a restart mid-change. In "
                "that case run %s, jog the carriage clear in +X, and retry."
                % (EXTRUDER_COUNT, self.release_macro))
        if not absent:
            return -1, "all docks occupied, nothing grabbed"
        if not grabbed:
            # Dock(s) empty with nothing held: those tools are out of the
            # machine. Nothing is on the carriage, which is a valid answer --
            # asking to pick one of them up fails later, in _grab, by name.
            return -1, "%s not in the machine (dock empty, nothing grabbed)" % names
        if len(absent) == 1:
            return absent[0], "T%d out of its dock and grabbed" % absent[0]
        raise FFToolchangeError(
            "cannot identify the mounted tool: a tool is grabbed but %d docks "
            "are empty (%s). Dock the tools that are not in use, then retry."
            % (len(absent), names))

    def _current_tool_or_none(self, eventtime=None):
        """Non-throwing variant, for reporting only."""
        try:
            return self._derive_current_tool(eventtime)
        except FFToolchangeError as err:
            return None, str(err)

    def _dock(self, tool):
        tool_object = self.tools[tool]
        if not tool_object.has_dock():
            raise FFToolchangeError(
                "T%d has no dock position ([ff_tool %d] dock_x/dock_y) --"
                " run FF_IMPORT_FIRMWARE_CONFIG and SAVE_CONFIG" % (tool, tool))
        return tool_object.dock_x + self.x_correction, tool_object.dock_y

    def _extruder_name(self, tool):
        return self.tools[tool].extruder_name

    def _sync_shared_extruder_stepper(self, tool):
        """Connect the one physical filament stepper to `tool`'s motion queue.

        Only with [ff_extruder]: there [extruder] owns the stepper and the
        logical extruders have none, so it has to follow the tool."""
        if not self.shared_stepper:
            return
        extruder_name = self._extruder_name(tool)
        self.gcode.respond_info(
            "ff_toolchange: syncing shared extruder stepper -> %s"
            % extruder_name)
        self._run(
            'SYNC_EXTRUDER_MOTION EXTRUDER=extruder MOTION_QUEUE=%s'
            % extruder_name)

    def _current_max_accel(self):
        toolhead = self.printer.lookup_object('toolhead')
        return toolhead.get_status(self.reactor.monotonic())['max_accel']

    @staticmethod
    def _parse_axes(raw, error, what):
        """'xyz' -> 'XYZ', rejecting anything that is not an axis letter."""
        axes = ''.join(sorted(set(raw.strip().upper())))
        not_axis_letters = [letter for letter in axes if letter not in 'XYZ']
        if not_axis_letters:
            raise error("%s: expected letters from XYZ, got '%s'"
                        % (what, raw))
        return axes

    def _restore_axis_arg(self, gcmd):
        return self._parse_axes(gcmd.get('RESTORE_AXIS', self.restore_axis),
                                gcmd.error, 'RESTORE_AXIS')

    def _capture_position(self):
        """The G-code position the change is about to disturb."""
        gcode_move = self.printer.lookup_object('gcode_move')
        return list(gcode_move.get_status()['gcode_position'])

    def _travel_protected(self, axes):
        """Does a change that restores `axes` raise, retract and unretract?

        Only one that restores X or Y does, as in the original, unless
        protect_every_change is on (N4S4): then every change does, and one
        that restores nothing simply leaves the tool raised and retracted."""
        return ((('X' in axes or 'Y' in axes) or self.protect_every_change)
                and (self.restore_z_hop > 0. or self.restore_retract > 0.
                     or (self.purge_retract or 0.) > 0.
                     or self.tower_repeat_retract > 0.))

    def _position_is_in_prime_tower(self, pos):
        """Is the G-code position `pos` over the registered prime tower?"""
        geometry = self.prime_tower_geometry
        if geometry is None:
            return False
        cx, cy, hx, hy, cos_a, sin_a, _rotation = geometry
        dx, dy = pos[0] - cx, pos[1] - cy
        # Rotate the point back into the tower's local frame and test the
        # real rectangle. This avoids treating nearby model geometry as tower
        # merely because it lies in the larger rotation-safe mesh bounds.
        local_x = cos_a * dx + sin_a * dy
        local_y = -sin_a * dx + cos_a * dy
        return abs(local_x) <= hx and abs(local_y) <= hy

    def _pickup_retract(self, tool, explicit_purge=False):
        """(distance, dwell) for this tool's next departure from its dock.

        A pickup armed with TOOLCHANGE_PREPARE_PICKUP is followed by a purge
        line, so it takes the stronger purge_retract. With a prime tower
        registered the first pickup of a tool in the job does the same, while
        a tool the slicer has already unloaded once takes tower_repeat_retract
        so the two retracts do not stack. Everything else is the ordinary
        restore_retract -- which is all a change that uses none of this gets.
        """
        purge = (self.restore_retract if self.purge_retract is None
                 else self.purge_retract)
        if explicit_purge:
            return purge, True
        if self.prime_tower_geometry is not None:
            if self.job_tool_mask & (1 << tool):
                return self.tower_repeat_retract, False
            return purge, True
        return self.restore_retract, False

    def _retract_in_dock(self):
        """Retract the newly locked tool before it leaves its dock.

        The lock macro is synchronous (STEPPER_LOCK ends in M400), so the
        tool and its electrical contacts are seated when this is called.
        Relative E is borrowed for the move, and RESTORE_GCODE_STATE keeps
        the slicer's own E coordinate. Returns the distance retracted.

        The distance is this pickup's plan (_pickup_retract) when _toolchange
        made one, restore_retract otherwise.
        """
        retract, dwell = self._dock_retract or (self.restore_retract, False)
        if retract <= 0.:
            return 0.
        extruder = self.printer.lookup_object('toolhead').get_extruder()
        if not extruder.get_status(
                self.reactor.monotonic())['can_extrude']:
            self.gcode.respond_info(
                "ff_toolchange: in-dock retract skipped because the"
                " mounted tool is below minimum extrusion temperature")
            return 0.
        self._run('SAVE_GCODE_STATE NAME=_ff_dock_retract')
        try:
            self._run('M83')
            self._run('G1 E-%.3f F%d' % (retract, self.restore_retract_feed))
            if dwell and self.purge_retract_dwell_ms > 0:
                # Let the nozzle pressure settle before the tool is drawn out.
                self._run('G4 P%d' % self.purge_retract_dwell_ms)
        finally:
            self._run('RESTORE_GCODE_STATE NAME=_ff_dock_retract')
        return retract

    def _raise_before_docking(self, pos):
        """Raise the mounted nozzle before it crosses the print to its dock.

        Z stays raised through the release and the grab; _restore_position
        lowers it once the new tool is back over the target X/Y.
        """
        if self.restore_z_hop <= 0.:
            return
        self._run('SAVE_GCODE_STATE NAME=_ff_dock_zhop')
        try:
            self._run('G90')
            self._run('G1 Z%.3f F%d'
                      % (pos[2] + self.restore_z_hop, self.restore_z_feed))
        finally:
            self._run('RESTORE_GCODE_STATE NAME=_ff_dock_zhop')

    def _restore_position(self, axes, pos, protected=False,
                          return_retract=0.):
        """Put the toolhead back where the change found it.

        A GCODE position is captured and replayed, not a machine one, so it
        is read back through whatever offsets are in force AFTER the change:
        the new tool's nozzle goes where the old tool's nozzle was, which is
        the point of the parameter.

        X/Y first and Z last: descending before the carriage is over the
        target would drag the nozzle across the part. With `protected` the
        trip is made restore_z_hop higher, and the Z descent is followed by
        the unretract of the filament pulled back in the dock.

        Restoring Z after a PARK is the one sharp edge. Parking zeroes the
        tool offsets, so the same G-code Z is a different machine Z -- by
        this tool's nozzle-to-eddy-trigger gap (~3.2 mm). Ask for Z on an
        UNSELECT_TOOL only if you mean it; XY is the safe default.
        """
        if not axes:
            return
        xy_move = ' '.join('%s%.3f' % (letter, pos[i])
                           for i, letter in enumerate('XY') if letter in axes)
        hop = protected and bool(xy_move) and self.restore_z_hop > 0.
        unretract = (min(return_retract, self.restore_unretract)
                     if protected and xy_move else 0.)
        # The sequence has already put the modal state back; borrow it and
        # return it rather than leaving G90 and the restore feed behind.
        self._run('SAVE_GCODE_STATE NAME=_ff_restore_axis')
        try:
            self._run('G90')
            if hop:
                # The new tool's Z frame differs from the old one's, so the
                # hop is applied again here rather than assumed.
                self._run('G1 Z%.3f F%d'
                          % (pos[2] + self.restore_z_hop, self.restore_z_feed))
            if xy_move:
                if (self.restore_via_corridor and 'X' in axes and 'Y' in axes
                        and pos[0] >= self.x_safe - CORRIDOR_MARGIN):
                    # The carriage stands on the safe column after the dock
                    # moves: change Y there, and only then go out to X.
                    self._run('G1 Y%.3f F%d' % (pos[1], self.restore_feed))
                    self._run('G1 X%.3f F%d' % (pos[0], self.restore_feed))
                else:
                    self._run('G1 %s F%d' % (xy_move, self.restore_feed))
            if hop:
                self._run('G1 Z%.3f F%d' % (pos[2], self.restore_z_feed))
            if unretract > 0.:
                self._run('M83')
                self._run('G1 E%.3f F%d'
                          % (unretract, self.restore_unretract_feed))
            if 'Z' in axes:
                self._run('G1 Z%.3f F%d' % (pos[2], self.restore_feed))
        finally:
            self._run('RESTORE_GCODE_STATE NAME=_ff_restore_axis')

    @contextlib.contextmanager
    def _snapshot_motion_state(self):
        """Snapshot the motion state on entry, put it back on exit.

        Captured before the sequence touches anything: the live accel limit
        and the modal G-code state. The exit is unconditional, success and
        failure alike, matching the app (MOTOR_STOP + SET_VELOCITY_LIMIT
        ACCEL=20000 run on every path of doGrab/doReleaseExtruderLatest past
        their prechecks), so a raw Klipper error cannot leak reduced accel
        or an energised lock driver.

        The dock moves force G90 and leave the modal feedrate at the last
        sequence feed; the app leaks both (its user is the touchscreen,
        which never issues a bare G1), but a slicer move without F after a
        mid-print toolchange must not run at dock speeds -- so the exit also
        restores the pre-sequence mode and feedrate."""
        # gcode_move always exists -- toolhead.py:297 loads it
        # unconditionally with its other standard modules.
        modal = self.printer.lookup_object('gcode_move').get_status()
        absolute, speed = (modal['absolute_coordinates'], modal['speed'])

        restore_accel = self.accel_restore or self._current_max_accel()
        status = self.printer.lookup_object('toolhead').get_status(
            self.reactor.monotonic())
        limits = ' SQUARE_CORNER_VELOCITY=%.17g MINIMUM_CRUISE_RATIO=%.17g'
        restore_limits = limits % (status['square_corner_velocity'],
                                   status['minimum_cruise_ratio'])
        try:
            self._run('SET_VELOCITY_LIMIT' + limits % (
                self.corner_velocity, self.minimum_cruise_ratio))
            yield
        finally:
            self._run(self.stop_macro)
            self._run('SET_VELOCITY_LIMIT ACCEL=%d%s'
                      % (restore_accel, restore_limits))

            if not absolute:
                self._run('G91')
            if speed > 0.:
                self._run('G1 F%.3f' % speed)

    def _ensure_homed(self, axes='xyz'):
        """Docking is an X/Y motion only (the docks ride on the gantry), so
        a release needs just 'xy' -- that is what lets the G28 wrapper in
        ff-toolchange.cfg dock a mounted tool before homing Z."""
        toolhead = self.printer.lookup_object('toolhead')
        homed = toolhead.get_status(self.reactor.monotonic())['homed_axes']
        if not all(a in homed for a in axes):
            if not self.auto_home:
                raise FFToolchangeError(
                    "printer is not homed -- run G28 first "
                    "(or set auto_home: True in [ff_toolchange])")
            self._run('G28 ' + ' '.join(axes.upper()))

    # ---------------- grab ----------------

    def _move_to_dock_y(self, dock_y):
        # Called with the tool frame suspended, so these are machine XY.
        # The segment between two X<=x_safe endpoints stays in the clear
        # half-plane. Starting outside it requires an X-only retreat first.
        position = self.printer.lookup_object('toolhead').get_position()
        r = self.corner_radius
        dy = dock_y - position[1]
        if r > 0. and abs(dy) >= r and position[0] <= self.x_safe:
            # Arrive in the lane already heading +X: run in Y at
            # x_safe - r, then a quarter arc centred on (x_safe, dock_y -+ r)
            # ends at (x_safe, dock_y). The whole path stays at X <= x_safe.
            side = 1. if dy > 0. else -1.
            self._run('G1 X%.3f Y%.3f F%d'
                      % (self.x_safe - r, dock_y - side * r, self.fast_feed))
            self._run('%s X%.3f Y%.3f I%.3f J0'
                      % ('G2' if side > 0. else 'G3', self.x_safe, dock_y, r))
        elif position[0] <= self.x_safe:
            self._run('G1 X%.3f Y%.3f F%d'
                      % (self.x_safe, dock_y, self.fast_feed))
        else:
            self._run('G1 X%.3f F%d' % (self.x_safe, self.fast_feed))
            self._run('G1 Y%.3f' % dock_y)

    def _seating_ease_distance(self):
        # Start braking early enough to stop at contact_accel without a
        # high-acceleration speed drop inside the rubber.
        return max(self.ease_distance,
                   self.contact_speed ** 2 / (2. * self.contact_accel))

    def _contact_exit(self, dock_x):
        exit_x = dock_x - self.contact_depth - self.contact_margin
        if exit_x <= self.x_safe:
            raise FFToolchangeError('Rubber contact region overlaps the dock clearance corridor')
        if dock_x - self._seating_ease_distance() <= self.x_safe:
            raise FFToolchangeError('Gentle braking region overlaps the dock clearance corridor')
        return exit_x

    @contextlib.contextmanager
    def _contact_profile(self):
        th = self.printer.lookup_object('toolhead')
        ratio = th.get_status(self.reactor.monotonic())['minimum_cruise_ratio']
        try:
            # Pure acceleration/deceleration sections must not be reshaped
            # into short cruise plateaus by minimum_cruise_ratio.
            self._run('SET_VELOCITY_LIMIT MINIMUM_CRUISE_RATIO=0')
            yield
        finally:
            self._run('SET_VELOCITY_LIMIT ACCEL=%d MINIMUM_CRUISE_RATIO=%.17g'
                      % (self.accel_move, ratio))

    def _soft_seat(self, dock_x, on_brake=None):
        th = self.printer.lookup_object('toolhead')
        ease_x = dock_x - self._seating_ease_distance()
        exit_x = min(self._contact_exit(dock_x), ease_x)
        with self._contact_profile():
            current_x = th.get_position()[0]
            if current_x > exit_x:
                # Retry starts at the seated position: back out gently.
                self._run('SET_VELOCITY_LIMIT ACCEL=%.3f' % self.contact_accel)
                self._run('G1 X%.6f F%.3f' % (exit_x, self.withdrawal_speed * 60.))
                current_x = exit_x
            if current_x < exit_x - 1e-6:
                self._run('SET_VELOCITY_LIMIT ACCEL=%d' % self.accel_move)
                self._run('G1 X%.6f F%d' % (exit_x, self.fast_feed))
            if exit_x < ease_x - 1e-6:
                self._run('SET_VELOCITY_LIMIT ACCEL=%d' % self.accel_move)
                self._run('G1 X%.6f F%.3f' %
                          (ease_x, self.contact_speed * 60.))
            self._run('SET_VELOCITY_LIMIT ACCEL=%.3f' % self.contact_accel)
            if on_brake is not None:
                th.register_lookahead_callback(on_brake)
            # Keep the contact speed through the ease boundary. Only the
            # acceleration limit changes; braking stops us at the endpoint.
            self._run('G1 X%.6f F%.3f' % (dock_x, self.contact_speed * 60.))
            self._wait_moves()

    def _fast_withdraw(self, target_x):
        # Leaving a dock empty: after a successful unlock, or a pickup
        # attempt that never actuated the lock. Failed unlock never comes here.
        self._run('SET_VELOCITY_LIMIT ACCEL=%d' % self.accel_move)
        self._run('G1 X%.6f F%d' % (target_x, self.fast_feed))

    def _carried_withdraw(self, dock_x, target_x):
        # A picked tool leaves the rubber in one gentle move, then travels.
        # Nothing between the two flushes the lookahead, so the gentle move
        # hands over to the fast one without stopping.
        exit_x = self._contact_exit(dock_x)
        with self._contact_profile():
            self._run('SET_VELOCITY_LIMIT ACCEL=%.3f' % self.contact_accel)
            self._run('G1 X%.6f F%.3f' % (exit_x, self.withdrawal_speed * 60.))
            self._run('SET_VELOCITY_LIMIT ACCEL=%d' % self.accel_move)
            self._run('G1 X%.6f F%d' % (target_x, self.fast_feed))

    def _afc_will_restore(self):
        """Is this change one AFC saved a position for and will move back
        from? Only then is an in-dock retract given back at the target."""
        afc = self.printer.lookup_object('AFC', None)
        return (afc is not None and getattr(afc, 'in_toolchange', False)
                and getattr(afc, 'position_saved', False))

    def _hook_afc_restore(self):
        """Give the in-dock retract back right after AFC's restore_pos.

        AFC moves the head back over the print at the end of CHANGE_TOOL and
        offers no macro after that move, so its bound method is wrapped on
        the instance. Without AFC, or with dock_retract 0, nothing is
        wrapped and nothing changes."""
        afc = self.printer.lookup_object('AFC', None)
        if afc is None or self.dock_retract <= 0.:
            return
        original = getattr(afc, 'restore_pos', None)
        if original is None or getattr(original, '_ff_dock_unretract', False):
            return

        def restore_pos(*args, **kwargs):
            try:
                result = original(*args, **kwargs)
            except Exception:
                # The head is not where the filament was owed; drop it.
                self.pending_unretract = 0.
                raise
            self._unretract_at_target()
            return result
        restore_pos._ff_dock_unretract = True
        afc.restore_pos = restore_pos

    def _retract_in_dock(self, tool):
        """Retract the newly locked head before it leaves its dock.

        The lock macro is synchronous (STEPPER_LOCK ends in M400), so the
        head is seated when this is called. Relative E is borrowed for the
        move, and RESTORE_GCODE_STATE keeps the slicer's own E coordinate."""
        if self.dock_retract <= 0. or not self._afc_will_restore():
            return
        self._run('ACTIVATE_EXTRUDER EXTRUDER=%s' % self._extruder_name(tool))
        extruder = self.printer.lookup_object('toolhead').get_extruder()
        if not extruder.get_status(self.reactor.monotonic())['can_extrude']:
            self.gcode.respond_info(
                "ff_toolchange: in-dock retract skipped because T%d is"
                " below minimum extrusion temperature" % tool)
            return
        self._run('SAVE_GCODE_STATE NAME=_ff_dock_retract')
        try:
            self._run('M83')
            self._run('G1 E-%.3f F%d'
                      % (self.dock_retract, self.dock_retract_feed))
        finally:
            self._run('RESTORE_GCODE_STATE NAME=_ff_dock_retract')
        self.pending_unretract = self.dock_retract

    def _unretract_at_target(self):
        owed, self.pending_unretract = self.pending_unretract, 0.
        amount = min(owed, self.dock_unretract)
        if amount <= 0.:
            return
        self._run('SAVE_GCODE_STATE NAME=_ff_dock_unretract')
        try:
            self._run('M83')
            self._run('G1 E%.3f F%d' % (amount, self.dock_unretract_feed))
        finally:
            self._run('RESTORE_GCODE_STATE NAME=_ff_dock_unretract')

    def _grab(self, tool):
        """Port of CommMgr::doGrabExtruderLatest @0x7a8190."""
        dock_x, dock_y = self._dock(tool)
        self._contact_exit(dock_x)

        # Precheck: the target must be detected in its dock (20 x 50 ms).
        # No motion at all on failure.
        self._wait_moves()
        if not self._poll_until(lambda: self._in_location(tool),
                                LOCATION_TIMEOUT):
            raise FFToolchangeError(
                "T%d is not in its dock -- cannot pick it up "
                "(firmware error E%04d)" % (tool, ERR_NOT_IN_DOCK_BASE + tool))

        with self._snapshot_motion_state():
            self._run('SET_VELOCITY_LIMIT ACCEL=%d' % self.accel_move)
            # dock_x/dock_y are machine coordinates: the dance has to run
            # with no tool frame at all. On a failed grab it stays off,
            # which is the truth -- nothing is mounted.
            self._set_tool_frame(None)
            self._run('G90')
            self._move_to_dock_y(dock_y)

            # Up to 3 attempts; within each, poll up to 1 s for the grab
            # sensor before energising the motor.
            for attempt in range(GRAB_ATTEMPTS):
                # Re-engage the dock at the top of EVERY attempt, as the app
                # does, so the back-off is undone before the next round of
                # polling. Without it, attempts 2 and 3 poll from the
                # backed-off position and can never mate.
                self._soft_seat(dock_x)
                self._wait_moves()

                # the app sleeps before its first poll
                # TODO: do we need this? only experiment can show that
                # self._sleep(POLL_INTERVAL)

                if self._poll_until(self._grab_sensor, SEAT_TIMEOUT):
                    self._run(self.grab_macro)
                    if retract_in_dock:
                        # Select this tool's heater and motion queue before
                        # touching E, and retract before the pullback can
                        # draw an ooze string out of the dock.
                        self._run('ACTIVATE_EXTRUDER EXTRUDER=%s'
                                  % self._extruder_name(tool))
                        self._sync_shared_extruder_stepper(tool)
                        return_retract = self._retract_in_dock()
                    # The pullback feed is the app's literal F4800
                    # (@0x7a9074), NOT the calibrated slow feed.
                    self._run('G1 X%.3f F%d'
                              % (dock_x - self.grab_pullback, PULLBACK_FEED))
                    self._run(self.grab2_macro)
                    break

                logging.info("ff_toolchange: grab attempt %d/%d for T%d"
                             " failed, backing off",
                             attempt + 1, GRAB_ATTEMPTS, tool)
                self._stats_call('note_failed_attempt', 'grab', tool)

                self._fast_withdraw(self._contact_exit(dock_x))
                self._wait_moves()
                self._sleep(BACKOFF_WAIT)

            else:
                raise FFToolchangeError(
                    "grab sensor never activated for T%d after %d attempts"
                    % (tool, GRAB_ATTEMPTS))

            self._carried_withdraw(dock_x, self.x_safe)
            self._wait_moves()

            # Verify: the tool must have LEFT its dock and the grab sensor
            # must be engaged. (doGrabExtruderLatest: !inLocation && grab)
            triggered = self._poll_until(
                lambda: (not self._in_location(tool)) and self._grab_sensor(),
                VERIFY_TIMEOUT)
            if not triggered:
                raise FFToolchangeError(
                    "T%d pickup could not be verified: in_dock=%s"
                    " grab_sensor=%s (firmware error E%04d)"
                    % (tool, self._in_location(tool), self._grab_sensor(),
                       ERR_GRAB_VERIFY_BASE + tool))

            # The app activates the extruder and applies the tool offsets
            # INSIDE doGrabExtruderLatest, before MOTOR_STOP and while accel
            # is still 8000 -- so the two SET_GCODE_OFFSET MOVE=1 moves run at
            # approach accel, not at the restored limit.
            self._run('ACTIVATE_EXTRUDER EXTRUDER=%s'
                      % self._extruder_name(tool))
            self._sync_shared_extruder_stepper(tool)
            self._set_tool_frame(tool)
            # Tool is on the carriage and verified: its runout / clog
            # sensors become the live ones (the app does this 3 s later
            # from a thread; here the grab moves are already complete).
            self._arm_runout(tool)

    # ---------------- release ----------------

    def _release(self, tool):
        """Port of CommMgr::doReleaseExtruderLatest @0x7aa394.

        The app supervises the lock stepper by polling getManualStepperStatus
        (0 = no report yet, 1 = endstop triggered, 2 = move ended without
        trigger) -- values its doApiResponse greps out of the raw gcode
        response text. In-process we get the same signal synchronously: this
        fork's manual_stepper re-raises on "endstop not triggered"
        (manual_stepper.py:98-106, via homing.py's "No trigger on
        manual_stepper gear_stepper"), so MOTOR_RELEASE returning normally IS
        status 1 and raising IS status 2. The app's 40 x 50 ms wait window
        therefore has nothing left to wait for. One micro-divergence,
        deliberate: after the third failed unlock the app fires a fourth
        MOTOR_RELEASE it never supervises (it re-issues before checking its
        counter); we stop at three rather than energise the motor with no one
        watching."""
        dock_x, dock_y = self._dock(tool)
        self._contact_exit(dock_x)

        # Sensors off first (changeExtruderChannel @0x79750c disarms before
        # the head swap): nothing the carriage does at the dock may fire a
        # runout.
        self._disarm_runout()

        # Precheck: this tool's dock must read EMPTY (the tool is on the
        # carriage). 20 x 50 ms; no motion at all on failure.
        self._wait_moves()
        if not self._poll_until(lambda: not self._in_location(tool),
                                LOCATION_TIMEOUT):
            raise FFToolchangeError(
                "T%d reads as already in its dock -- cannot release "
                "(firmware error E%04d)"
                % (tool, ERR_ALREADY_IN_DOCK_BASE + tool))

        with self._snapshot_motion_state():
            self._run('SET_VELOCITY_LIMIT ACCEL=%d' % self.accel_move)
            # dock_x/dock_y are machine coordinates: the dance has to run
            # with no tool frame at all. On a failed grab it stays off,
            # which is the truth -- nothing is mounted.
            self._set_tool_frame(None)
            self._run('G90')
            # Release approach to safe X / dock Y, once, outside the retry
            # loop.
            self._move_to_dock_y(dock_y)

            for attempt in range(RELEASE_ATTEMPTS):
                callback = (self.release_overlap.overlap_prepare(tool)
                            if self.release_overlap is not None else None)
                self._soft_seat(dock_x, on_brake=callback)
                self._wait_moves()

                # Endpoint confirmation remains mandatory before retreat.
                # The optional file-output experiment starts on supported rail.
                if not self._poll_until(lambda: self._in_location(tool),
                                        SEAT_TIMEOUT):
                    if self.release_overlap is not None:
                        self.release_overlap.overlap_abort(tool)
                        raise FFToolchangeError(
                            'T%d release failed: missing endpoint seating confirmation' % tool)
                    logging.info(
                        "ff_toolchange: release attempt %d/%d for T%d: tool"
                        " never read as seated, re-approaching",
                        attempt + 1, RELEASE_ATTEMPTS, tool)
                    self._stats_call('note_failed_attempt', 'release', tool)
                    continue

                if self.release_overlap is not None:
                    self.release_overlap.overlap_finish(tool)
                    break

                for _ in range(RELEASE_RETRIES):
                    try:
                        self._run(self.release_macro)
                        break
                    except self.printer.command_error:
                        logging.info(
                            "ff_toolchange: MOTOR_RELEASE endstop not"
                            " triggered for T%d, re-issuing", tool)
                        self._stats_call('note_failed_attempt', 'release',
                                         tool)
                else:
                    continue

                break

            else:
                # The app picks the message text by which sensor disagrees
                # (E0146 "Unlock sensor not triggered" vs E0140 "Extruder
                # dock sensor not triggered").
                detail = ("unlock endstop never triggered"
                          if self._in_location(tool)
                          else "tool never read as seated in its dock")
                raise FFToolchangeError(
                    "T%d release failed: %s (firmware error E%04d)"
                    % (tool, detail, ERR_RELEASE_FAILED_BASE + tool))

            # Retreat happens only on success; on failure the app leaves the
            # carriage at the dock (and so do we -- the finally-clause only
            # de-energises and restores limits, it does not move).
            self._fast_withdraw(self.x_safe)
            self._wait_moves()

            # Verify: tool in its dock AND nothing held.
            # (doReleaseExtruderLatest: inLocation && !grab)
            triggered = self._poll_until(
                lambda: self._in_location(tool) and not self._grab_sensor(),
                VERIFY_TIMEOUT)
            if not triggered:
                raise FFToolchangeError(
                    "state error after releasing T%d: in_dock=%s"
                    " grab_sensor=%s (firmware error E%04d)"
                    % (tool, self._in_location(tool), self._grab_sensor(),
                       ERR_RELEASE_STATE))

    # ---------------- commands ----------------

    def _toolchange(self, gcmd, tool):
        if tool < 0 or tool >= EXTRUDER_COUNT:
            raise gcmd.error("TOOLCHANGE: INDEX must be 0..%d, got %d"
                             % (EXTRUDER_COUNT - 1, tool))
        # Resolved here rather than per command, so T<n> and TOOLCHANGE --
        # which is what a file actually issues -- honour RESTORE_AXIS and the
        # [ff_toolchange] restore_axis default the same way SELECT_TOOL does.
        restore_axis = self._restore_axis_arg(gcmd)
        # Captured before anything moves; replayed only if the change
        # succeeded, since a half-finished sequence has no position worth
        # returning to.
        resume = (self._capture_position()
                  if restore_axis or self.protect_every_change else None)
        protected = self._travel_protected(restore_axis)
        return_retract = 0.
        # For [ff_stats]: the change is timed from the moment the motion that
        # was already queued has finished, and a failure is filed under the
        # stage it happened in.
        stats_token = None
        stats_stage = 'prepare'
        stats_error = None
        completed = False
        current = None
        self.changing = True
        # A retract owed by an earlier change that AFC never moved back from
        # is dropped, not given back somewhere unrelated.
        self.pending_unretract = 0.
        try:
            self._wait_moves()
            stats_token = self._stats_call('toolchange_begin', tool)
            self._ensure_homed()
            # Strict derivation here: acting on a stale or ambiguous hint
            # would mean releasing the wrong tool -- moving to another tool's
            # dock and dropping the one we are actually carrying into it.
            current, _ = self._derive_current_tool()
            restore_back, no_tower_change = self._return_axes(
                restore_axis, resume, current, tool)
            if current != tool:
                # This pickup's dock retract, planned once: an armed purge
                # hint is consumed by the pickup it was meant for.
                self._dock_retract = self._pickup_retract(
                    tool, explicit_purge=self.purge_pickup_armed)
                self.purge_pickup_armed = False
                if current >= 0:
                    if protected:
                        self._raise_before_docking(resume)
                    stats_stage = 'release'
                    self._release(current)
                # _grab activates the extruder and applies the tool offsets,
                # as the app does inside doGrabExtruderLatest.
                stats_stage = 'grab'
                return_retract = self._grab(tool, retract_in_dock=protected)
                stats_stage = 'finish'
                if no_tower_change and self.no_tower_prime_macro:
                    self._run('%s TOOL=%d' % (self.no_tower_prime_macro, tool))
            else:
                # Same tool re-selected: still re-activate and re-apply, so
                # the first selection after a RESTART, or after an aborted
                # change that left the frame off, does not leave the mounted
                # tool offset-less. Both calls are idempotent and nothing
                # moves -- SELECT_TOOL on the mounted head is the recovery.
                self._run('ACTIVATE_EXTRUDER EXTRUDER=%s'
                          % self._extruder_name(tool))
                self._sync_shared_extruder_stepper(tool)
                self._set_tool_frame(tool)
                self._arm_runout(tool)
            self.job_tool_mask |= 1 << tool
            # No channel to announce. FlashForge's virtual_sdcard tracked one
            # so it could rewrite bare M104/M109 and SET_PRESSURE_ADVANCE per
            # channel. Upstream needs none: both apply to the ACTIVE extruder,
            # which _grab has just set to this tool.
            stats_stage = 'restore'
            if resume is not None:
                # Re-selecting the mounted tool crossed nothing and retracted
                # nothing, so it keeps the plain X/Y-first return.
                self._restore_position(
                    restore_back, resume,
                    protected=protected and current != tool,
                    return_retract=return_retract)
            completed = True
        except FFToolchangeError as err:
            stats_error = str(err)
            raise gcmd.error(str(err))
        except self.printer.command_error as err:
            stats_error = str(err) or 'klipper command error'
            # A raw Klipper error escaped the sequence. The finally-clauses
            # restored accel, motor and modal state, but the gcode X/Y offsets
            # may still be zeroed and no tool offsets applied -- tell the
            # operator before they resume anything.
            self.gcode.respond_info(
                "ff_toolchange: toolchange aborted mid-sequence; gcode"
                " offsets may be zeroed. Run TOOLCHANGE_STATUS, then"
                " SELECT_TOOL T=<n> again before resuming a print.")
            raise
        finally:
            self.changing = False
            self._dock_retract = None
            if stats_token is not None:
                self._stats_call(
                    'toolchange_end', stats_token, current, tool, completed,
                    stats_stage,
                    stats_error or (None if completed
                                    else 'unexpected error'))

    def _return_axes(self, restore_axis, resume, current, tool):
        """(axes to restore, True for a change without a prime tower).

        N4S4. Replaying X/Y puts the new tool back where the old nozzle was.
        Over the printed model that is wrong: the new tool would descend onto
        the part and leave a dot before travelling on to the prime tower. So
        X/Y are left out, and the tool stays raised and retracted for the
        slicer's own travel, when
          * a prime tower is registered (TOOLCHANGE_SET_PRIME_TOWER) and the
            change was issued outside it;
          * the first pickup was armed with TOOLCHANGE_PREPARE_PICKUP, since a
            purge line follows it; or
          * no_tower_prime_macro is configured and no tower is registered.
        Without any of these the change is exactly what it was.
        """
        restore_xy = 'X' in restore_axis or 'Y' in restore_axis
        if not restore_xy:
            return restore_axis, False
        tower = self.prime_tower_geometry
        initial_pickup = current < 0 and self.purge_pickup_armed
        no_tower = (current >= 0 and tower is None
                    and bool(self.no_tower_prime_macro))
        off_tower = (current >= 0 and tower is not None
                     and not self._position_is_in_prime_tower(resume))
        if initial_pickup:
            self.gcode.respond_info(
                "ff_toolchange: initial T%d pickup is followed by a purge"
                " line; skipping return to the final mesh point" % tool)
        elif no_tower:
            self.gcode.respond_info(
                "ff_toolchange: T%d selected without a prime tower; keeping"
                " the tool raised at the safe corridor for the post-heat"
                " chute prime" % tool)
        elif off_tower:
            self.gcode.respond_info(
                "ff_toolchange: T%d issued outside the registered prime"
                " tower; keeping the tool raised/retracted for the slicer's"
                " tower travel" % tool)
        else:
            return restore_axis, False
        return ''.join(a for a in restore_axis if a not in 'XY'), no_tower

    def _reset_gcode_position(self):
        """Invalidate gcode_move's position cache after a frame change.

        gcode_move caches last_position from position_with_transform(), and
        that cache is stale the instant anything under it moves. Before
        connect the transform is not in the chain yet and this would walk
        into a None next_transform, so the install is the gate."""
        if self.gcode_transform.next_transform is None:
            return
        self.printer.lookup_object('gcode_move').reset_last_position()

    def uncalibrated_tools(self):
        return [tool.index for tool in self.tools if not tool.calibrated()]

    def _station_z(self):
        """station_z from [ff_tool_offset] (TOOL_LOCATE_SENSOR), or None."""
        offsets = self.printer.lookup_object('ff_tool_offset', None)
        if offsets is None or offsets.station is None:
            return None
        return offsets.station[2]

    def _set_tool_frame(self, tool):
        """Make `tool` (or None for a bare carriage) the per-tool frame.

        Replaces CommMgr::setGrabGcodeOffsetMgr's two SET_GCODE_OFFSET
        commands. The app moved the toolhead as it applied them (MOVE=1);
        here nothing moves -- the frame is simply reinterpreted, and the
        restore move that ends every toolchange lands in the new frame. That
        is both the same net result and one fewer unexpected motion with the
        carriage at a dock.

        offset_x/offset_y are tool-to-tool DIFFERENCES against the base
        tool; offset_z is this tool's ABSOLUTE gap to the bed plane
        (~+3.2 mm, see _derive_offsets). Applying the gap on every grab --
        rather than once per print, as the app's setZOffsetWhenPrint does --
        is what makes Z=0 the bed plane whenever a tool is mounted, so a
        manual move after T<n> cannot drive the nozzle into the plate.

        reset_last_position() is not optional: gcode_move caches
        last_position from position_with_transform(), and that cache is
        stale the instant the frame changes."""
        self.gcode_transform.tool = tool
        self._reset_gcode_position()
        # An uncalibrated tool contributes no measured Z, so its frame is only
        # z_adjust and Z=0 stays at the station plane -- ~3.2 mm below the bed,
        # in the crash direction. Prints are gated on this; a hand-typed G1 Z0
        # is not, so say so as the frame goes on.
        if tool is not None and not self.tools[tool].calibrated():
            self.gcode.respond_info(
                "ff_toolchange: WARNING: T%d has no nozzle calibration --"
                " Z=0 is the station plane, ~3.2 mm BELOW the bed. Do not"
                " move Z down by hand; run CALIBRATE_TOOL_OFFSETS." % tool)

    def suspend_tool_frame(self):
        """Drop to raw machine coordinates -- the offset calibration probes
        there. Returns the tool that was in force, for the caller to log;
        restore_tool_frame() puts back whatever is actually mounted, which
        after a calibration is the honest answer rather than this one."""
        previous = self.gcode_transform.tool
        self._set_tool_frame(None)
        return previous

    def restore_tool_frame(self, gcmd=None):
        """Re-establish the frame of the mounted tool, if any."""
        tool, _reason = self._current_tool_or_none()
        if tool is None or tool < 0:
            self._set_tool_frame(None)
            return False
        self._set_tool_frame(tool)
        if gcmd is not None:
            gcmd.respond_info("ff_toolchange: T%d offsets re-applied" % tool)
        return True

    cmd_TOOLCHANGE_SET_PRINT_OFFSET_help = (
        "Apply the app's absolute print-start Z offset "
        "(NOZZLE=<degC> [BED=<degC>] [LAYER=<mm>] [PLATE=<mm>] "
        "[TOOL=<0..3>] | CLEAR=1)")

    def cmd_TOOLCHANGE_SET_PRINT_OFFSET(self, gcmd):
        """Absolute print-start Z offset, ported from BuildPage::startPrint
        @0x9fc148 (eddy G28 Z leaves the nozzle several mm below the nominal
        coordinate; the app fixes that with one SET_GCODE_OFFSET before M24):

            Z = t<tool>_offset_z - z_station_pos    (both extruder.json)
              + (nozzle_temp - 120) * tempOffset    (test.json)
              + 0.08  if bed_temp >= 100
              - 0.06  if 0 < trunc(layer*100) <= 10
              + zoffset.json[tool]                  (user's UI Z-tune)

        Magic constants, all read from the binary's startPrint body:
          120     nozzle reference temp, immediate `addiu -0x78` @0x9fc5e0
          0.08    hot-bed term, float @0xedc9b0; bed threshold 100 is the
                  `slti 0x64` @0x9fc628
          -0.06   thin-layer term, float @0xedc9b4; layer*100 uses float
                  100.0 @0xedc950, cutoff 10 is the `slti 0xb` @0x9fc6c8
        The JSON-sourced factors: tempOffset (testConfig+0xc, 0.00045 here),
        t*_offset_z / z_station_pos = nozzle-touch vs eddy-touch calibration
        against the fixed under-bed sensor. Derivation: docs/notes/40-offsets.md.

        Only the JOB terms are set here. The first line of the app's sum,
        the gap (nozzle_z - station_z + z_adjust), is the per-tool frame --
        already applied by every T<n> and carried by the transform, so
        adding it again would double it. What is left is global to the job
        rather than to a tool, which is exactly the layer homing_origin is:

            SET_GCODE_OFFSET Z = temp + bed + layer + plate + material
                                                       (+ the babystep,
                                                        which stays put)

        PLATE= (here) and TOOLCHANGE_SET_MATERIAL_OFFSET are N4S4's two
        additional, independent job terms: a build-plate correction and the
        active filament's. They are not part of the app's sum, and neither
        accumulates -- each is replaced, never added to.

        The X/Y this used to write are gone with the gap, for the same
        reason. What is left goes into the transform's own job_z rather
        than into homing_origin: SET_GCODE_OFFSET Z=0 cannot tell a job
        term from a babystep, so the app's exit block (@0x7a25f0) cleared
        both. CLEAR=1 -- what END/CANCEL calls now -- clears the job term
        and leaves the operator's number alone.

        Absolute, not incremental: re-issuing this mid-job replaces the
        previous job term rather than accumulating on top of it, so a
        per-layer caller cannot drift."""
        if gcmd.get_int('CLEAR', 0, minval=0, maxval=1):
            previous = self.job_z
            self.print_base_z = 0.0
            self.plate_z = 0.0
            self.material_z = 0.0
            self.job_z = 0.0
            self._reset_gcode_position()
            gcmd.respond_info("print Z offset cleared (was %+.3f); the"
                              " babystep and tool calibration stay"
                              % previous)
            return
        nozzle = gcmd.get_float('NOZZLE')
        bed = gcmd.get_float('BED', 0.)
        layer = gcmd.get_float('LAYER', 0.)
        plate = gcmd.get_float('PLATE', 0., minval=-0.5, maxval=0.5)
        tool = gcmd.get_int('TOOL', -1, minval=-1, maxval=EXTRUDER_COUNT - 1)
        if tool < 0:
            current, _reason = self._current_tool_or_none()
            tool = current if current is not None and current >= 0 else 0

        z_station = self._station_z()
        temp_coeff = self.temp_offset
        if not self.tools[tool].calibrated() or z_station is None:
            raise gcmd.error(
                "TOOLCHANGE_SET_PRINT_OFFSET: T%d nozzle_z and/or"
                " [ff_tool_offset] station_z are not calibrated -- cannot"
                " compute the print Z offset. Without it the eddy-homed Z is"
                " several mm too low; NOT printing is the safe choice. Run"
                " TOOL_LOCATE_SENSOR / TOOL_CALIBRATE_TOOL_OFFSET (or"
                " FF_IMPORT_FIRMWARE_CONFIG) and SAVE_CONFIG." % tool)
        nozzles = [tool_object.nozzle or (0.0, 0.0, 0.0)
                   for tool_object in self.tools]
        z_adjusts = [tool_object.z_adjust for tool_object in self.tools]
        z = (nozzle - 120.0) * temp_coeff
        if bed >= 100.0:
            z += 0.08
        int_layer = int(layer * 100.0)
        if 0 < int_layer <= 10:
            z += -0.06
        self.print_base_z = z
        self.plate_z = plate
        self.job_z = self.print_base_z + self.plate_z + self.material_z
        self._reset_gcode_position()
        gcmd.respond_info(
            "print Z offset for T%d: %.3f (temp %+.3f, bed %+.2f,"
            " layer %+.2f, plate %+.3f, material %+.3f); T%d frame"
            " carries gap %+.3f, z_adjust %+.3f"
            % (tool, self.job_z, (nozzle - 120.0) * temp_coeff,
               0.08 if bed >= 100.0 else 0.0,
               -0.06 if 0 < int_layer <= 10 else 0.0,
               self.plate_z, self.material_z, tool,
               nozzles[tool][2] - z_station, z_adjusts[tool]))

    cmd_TOOLCHANGE_SET_MATERIAL_OFFSET_help = (
        "Set the active filament's absolute print Z correction "
        "(VALUE=<-0.5..0.5mm> [MOVE=1])")

    def cmd_TOOLCHANGE_SET_MATERIAL_OFFSET(self, gcmd):
        """Replace the material component without accumulating or babystepping.

        Orca's Filament start G-code runs after T<n>, so a profile can issue
        this command whenever its material becomes active.  Repeating the
        same VALUE is idempotent.  When Z is homed and a tool is mounted,
        MOVE=1 (the default) applies the small correction as a dedicated Z
        move instead of folding it diagonally into the next prime-tower line.
        """
        value = gcmd.get_float('VALUE', minval=-0.5, maxval=0.5)
        move = gcmd.get_int('MOVE', 1, minval=0, maxval=1)
        previous = self.material_z
        if value == previous:
            gcmd.respond_info(
                "material Z offset unchanged at %+.3f; total print Z %+.3f"
                % (value, self.job_z))
            return

        gcode_move = self.printer.lookup_object('gcode_move')
        position = list(gcode_move.get_status()['gcode_position'])
        self.material_z = value
        self.job_z = self.print_base_z + self.plate_z + self.material_z
        self._reset_gcode_position()

        mounted, _reason = self._current_tool_or_none()
        toolhead = self.printer.lookup_object('toolhead')
        homed = toolhead.get_status(self.reactor.monotonic())['homed_axes']
        moved = move and mounted is not None and mounted >= 0 and 'z' in homed
        if moved:
            self._run('SAVE_GCODE_STATE NAME=_ff_material_z')
            try:
                self._run('G90')
                self._run('G1 Z%.3f F%d'
                          % (position[2], self.restore_z_feed))
            finally:
                self._run('RESTORE_GCODE_STATE NAME=_ff_material_z')

        gcmd.respond_info(
            "material Z offset %+.3f -> %+.3f; total print Z %+.3f%s"
            % (previous, value, self.job_z,
               " (Z moved)" if moved else ""))

    cmd_TOOLCHANGE_SET_PRIME_TOWER_help = (
        "Register or clear the current job's prime-tower XY bounds")

    def cmd_TOOLCHANGE_SET_PRIME_TOWER(self, gcmd):
        if gcmd.get_int('CLEAR', 0):
            self.prime_tower_geometry = None
            gcmd.respond_info("ff_toolchange: prime-tower geometry cleared")
            return
        width = gcmd.get_float('WIDTH', above=0.)
        depth = gcmd.get_float('DEPTH', width, above=0.)
        brim = gcmd.get_float('BRIM', 0., minval=0.)
        rotation = gcmd.get_float('ROT', 0.)
        safety = gcmd.get_float('SAFETY', 1., minval=0.)
        cx = gcmd.get_float('CENTER_X', None)
        cy = gcmd.get_float('CENTER_Y', None)
        if (cx is None) != (cy is None):
            raise gcmd.error(
                "TOOLCHANGE_SET_PRIME_TOWER: give both CENTER_X and CENTER_Y")
        if cx is None:
            x = gcmd.get_float('X')
            y = gcmd.get_float('Y')
            cx, cy = x + width / 2., y + depth / 2.
        hx, hy = width / 2. + brim + safety, depth / 2. + brim + safety
        angle = math.radians(rotation)
        self.prime_tower_geometry = (
            cx, cy, hx, hy, math.cos(angle), math.sin(angle), rotation)
        gcmd.respond_info(
            "ff_toolchange: prime tower center %.3f,%.3f half-size"
            " %.3fx%.3f rotation %.1f"
            % (cx, cy, hx, hy, rotation))

    cmd_TOOLCHANGE_PREPARE_PICKUP_help = (
        "Arm or clear the stronger retract for the next real tool pickup")

    def cmd_TOOLCHANGE_PREPARE_PICKUP(self, gcmd):
        self.purge_pickup_armed = bool(
            gcmd.get_int('ENABLE', 1, minval=0, maxval=1))

    cmd_TOOLCHANGE_BEGIN_JOB_help = (
        "Reset per-job tool pickup state before pre-print cleaning")

    def cmd_TOOLCHANGE_BEGIN_JOB(self, gcmd):
        self.job_tool_mask = 0

    cmd_TOOL_Z_ADJUST_help = (
        "Per-tool Z correction, applied live: TOOL_Z_ADJUST TOOL=<0..3> "
        "(ADJUST=<+/-mm> | VALUE=<mm>) [SAVE=1 to also persist]")

    def cmd_TOOL_Z_ADJUST(self, gcmd):
        """The per-tool counterpart of SET_GCODE_OFFSET Z_ADJUST.

        Klipper's babystep is one global number; this edits [ff_tool n]
        z_adjust instead, which the per-tool frame carries for that tool
        alone. The transform reads the derived offsets live, so
        refresh_offsets() is the whole application: if the tool is mounted
        the new value is in force before this returns, and if it is not, it
        is in force on the next grab. Either way the global offset -- the
        operator's babystep, the job terms -- is untouched.

        Live by default, persisted only on SAVE=1. The two are different
        acts: taking effect is what you want while a first layer is going
        down, and SAVE_CONFIG is a restart, which mid-print is not on offer.
        Staging every tweak also meant a config left permanently dirty by
        anyone dialling a number in by feel. Nothing moves -- as with
        SET_GCODE_OFFSET Z_ADJUST without MOVE=1, the frame shifts and the
        next move lands in it, which is what babystepping into a live print
        has to do."""
        tool = gcmd.get_int('TOOL', minval=0, maxval=EXTRUDER_COUNT - 1)
        adjust = gcmd.get_float('ADJUST', None)
        value = gcmd.get_float('VALUE', None)
        save = gcmd.get_int('SAVE', 0, minval=0, maxval=1)
        if (adjust is None) == (value is None):
            raise gcmd.error("TOOL_Z_ADJUST: give exactly one of ADJUST= or"
                             " VALUE=")
        tool_object = self.tools[tool]
        previous = tool_object.z_adjust
        updated = value if value is not None else previous + adjust
        tool_object.set_z_adjust(updated, save=bool(save))
        self.refresh_offsets()
        live = ("in the frame now, and lands on the next Z move (as"
                " SET_GCODE_OFFSET Z_ADJUST without MOVE=1 does)"
                if self.gcode_transform.tool == tool
                else "applies on the next grab of T%d" % tool)
        persisted = ("SAVE_CONFIG will persist it (and restart)" if save
                     else "not saved -- add SAVE=1, or repeat with SAVE=1"
                          " once you like it")
        gcmd.respond_info("T%d z_adjust %.3f -> %.3f, %s; %s"
                          % (tool, previous, updated, live, persisted))

    # ---------------- klipper-toolchanger command aliases ----------------

    def _tool_arg(self, gcmd, required=True):
        """klipper-toolchanger accepts T=<number> or TOOL=<name>."""
        tool = gcmd.get_int('T', None)
        if tool is None:
            name = gcmd.get('TOOL', None)
            if name is not None:
                name = name.strip()
                if name.upper().startswith('T') and name[1:].isdigit():
                    tool = int(name[1:])
                else:
                    raise gcmd.error("TOOL must be T0..T%d, got '%s'"
                                     % (EXTRUDER_COUNT - 1, name))
        if tool is None:
            if required:
                raise gcmd.error("T=<n> or TOOL=T<n> is required")
            return None
        if not 0 <= tool < EXTRUDER_COUNT:
            raise gcmd.error("T must be 0..%d" % (EXTRUDER_COUNT - 1))
        return tool

    cmd_SELECT_TOOL_help = ("Grab a head by its physical number (T=<n> |"
                            " TOOL=T<n>); T<n> is AFC's, through its map")

    def cmd_SELECT_TOOL(self, gcmd):
        self._toolchange(gcmd, self._tool_arg(gcmd))

    cmd_UNSELECT_TOOL_help = "Dock the mounted tool; same as TOOLCHANGE_PARK"

    def cmd_UNSELECT_TOOL(self, gcmd):
        tool = self._tool_arg(gcmd, required=False)
        if tool is not None:
            mounted, _reason = self._current_tool_or_none()
            if mounted != tool:
                raise gcmd.error("UNSELECT_TOOL: T%d is not the mounted tool"
                                 " (current %s)" % (tool, mounted))
        self.cmd_TOOLCHANGE_PARK(gcmd)

    cmd_FF_RUNOUT_ARM_help = ("Enable the mounted tool's clog sensor (and"
                              " disable the others); TOOL= overrides")

    def cmd_FF_RUNOUT_ARM(self, gcmd):
        tool = gcmd.get_int('TOOL', -1)
        if tool < 0:
            tool, reason = self._current_tool_or_none()
            if tool is None or tool < 0:
                raise gcmd.error("FF_RUNOUT_ARM: no tool mounted (%s)"
                                 % reason)
        elif tool >= EXTRUDER_COUNT:
            raise gcmd.error("FF_RUNOUT_ARM: TOOL must be 0..%d"
                             % (EXTRUDER_COUNT - 1))
        if not self.runout_motion:
            gcmd.respond_info("FF_RUNOUT_ARM: no clog sensors configured")
            return
        self._arm_runout(tool)
        gcmd.respond_info("clog sensor armed for T%d: %s"
                          % (tool, ", ".join(self._armed_sensors())))

    cmd_FF_RUNOUT_DISARM_help = "Disable every clog sensor"

    def cmd_FF_RUNOUT_DISARM(self, gcmd):
        self._disarm_runout()
        gcmd.respond_info("clog sensors disarmed")

    cmd_TOOLCHANGE_STATUS_help = "Report toolchanger sensor state"

    def cmd_TOOLCHANGE_STATUS(self, gcmd):
        self._wait_moves()
        tool, reason = self._current_tool_or_none()
        if tool is None:
            lines = ["current_tool=UNKNOWN", "  ! %s" % reason]
        else:
            lines = ["current_tool=%d  (%s)" % (tool, reason)]
        lines.append("  (derived from the dock sensors; nothing is stored)")
        applied = self.gcode_transform.tool
        if applied is None:
            lines.append("  frame applied: NONE -- raw machine coordinates."
                         " Z=0 is the station plane, ~3.2 mm BELOW the bed;"
                         " run SELECT_TOOL T=%s to re-apply%s"
                         % ("<n>" if tool is None or tool < 0 else "%d" % tool,
                            "" if tool is None or tool < 0
                            else " (nothing moves: it is already mounted)"))
        else:
            lines.append("  frame applied: T%d  (X %+.4f, Y %+.4f, Z %+.4f,"
                         " job Z %+.3f)"
                         % (applied, self.offset_x[applied],
                            self.offset_y[applied], self.offset_z[applied],
                            self.job_z))
            lines.append("  job Z parts: base %+.3f, plate %+.3f,"
                         " material %+.3f"
                         % (self.print_base_z, self.plate_z,
                            self.material_z))
        if self.runout_switch or self.runout_motion:
            lines.append("  runout sensors armed: %s"
                         % (", ".join(self._armed_sensors()) or "none"))
        if self.prime_tower_geometry is None:
            lines.append("  prime tower geometry: none")
        else:
            cx, cy, hx, hy, _cos_a, _sin_a, rotation = (
                self.prime_tower_geometry)
            lines.append("  prime tower: center %.3f,%.3f half-size"
                         " %.3fx%.3f rotation %.1f"
                         % (cx, cy, hx, hy, rotation))
        seen = ["T%d" % tool for tool in range(EXTRUDER_COUNT)
                if self.job_tool_mask & (1 << tool)]
        lines.append("  tools selected this job: %s"
                     % (", ".join(seen) if seen else "none"))
        for i, sensor in enumerate(self.dock_sensors):
            try:
                lines.append("  T%d in dock (%s): %s"
                             % (i, sensor, self._sensor(sensor)))
            except FFToolchangeError as err:
                lines.append("  T%d (%s): %s" % (i, sensor, err))
        for sensor in self.grab_sensors:
            try:
                lines.append("  grab (%s): %s"
                             % (sensor, self._sensor(sensor)))
            except FFToolchangeError as err:
                lines.append("  grab (%s): %s" % (sensor, err))

        lines.append("geometry ([ff_tool n] / [ff_toolchange]):")
        for tool_object in self.tools:
            if tool_object.calibrated():
                lines.append("  T%d nozzle (%.4f, %.4f, %.4f)  z_adjust %+.3f"
                             % (tool_object.index, tool_object.nozzle[0],
                                tool_object.nozzle[1], tool_object.nozzle[2],
                                tool_object.z_adjust))
            else:
                lines.append("  T%d nozzle NOT CALIBRATED"
                             " (zero X/Y, z_adjust only in Z)"
                             % tool_object.index)
        station_z = self._station_z()
        lines.append("  station_z     %s"
                     % ("%.4f" % station_z if station_z is not None
                        else "NOT CALIBRATED"))

        def series_line(option, values):
            lines.append("  %-14s[%s]"
                         % (option,
                            ", ".join("%.4f" % value for value in values)))

        series_line('dock_x',
                    [tool_object.dock_x if tool_object.has_dock()
                     else float('nan') for tool_object in self.tools])
        series_line('dock_y',
                    [tool_object.dock_y if tool_object.has_dock()
                     else float('nan') for tool_object in self.tools])
        missing = [tool_object.index for tool_object in self.tools
                   if not tool_object.has_dock()]
        if missing:
            lines.append("  ! no dock position for T%s -- run"
                         " FF_IMPORT_FIRMWARE_CONFIG and SAVE_CONFIG"
                         % ", T".join(str(i) for i in missing))
        series_line('offset_z', self.offset_z)
        series_line('offset_x', self.offset_x)
        series_line('offset_y', self.offset_y)
        lines.append("  offset_base   T%d" % self.offset_base)
        lines.append("  x_correction  %.4f" % self.x_correction)
        lines.append("  fast_feed     %d" % self.fast_feed)
        lines.append("  accel_move    %d" % self.accel_move)
        lines.append("  temp_offset   %.6f" % self.temp_offset)
        gcmd.respond_info("\n".join(lines))

    cmd_TOOLCHANGE_PARK_help = "Dock whatever tool is currently mounted"

    def cmd_TOOLCHANGE_PARK(self, gcmd):
        try:
            self._wait_moves()
            current, reason = self._derive_current_tool()
        except FFToolchangeError as err:
            raise gcmd.error(str(err))
        if current < 0:
            gcmd.respond_info("no tool mounted (%s)" % reason)
            return
        was_changing = self.changing
        self.changing = True
        try:
            self._ensure_homed('xy')
            bed_mesh = self.printer.lookup_object('bed_mesh', None)
            if (bed_mesh is not None and bed_mesh.get_mesh() is not None
                    and 'z' not in self.printer.lookup_object('toolhead').get_status(
                        self.reactor.monotonic())['homed_axes']):
                # Mesh compensation turns dock XY travel into Z motion, which
                # is forbidden before Z homing. Leave it clear even if parking
                # fails; restoring it would make the next attempt unsafe.
                self._run('BED_MESH_CLEAR')
                gcmd.respond_info("TOOLCHANGE_PARK: cleared active bed mesh"
                                  " because Z is unhomed")
            self._release(current)
        except FFToolchangeError as err:
            raise gcmd.error(str(err))
        finally:
            self.changing = was_changing

    def print_offset_ready(self, tool=None):
        """Can TOOLCHANGE_SET_PRINT_OFFSET succeed? Needs station_z and
        nozzle_z of the tool (all tools when tool is None)."""
        if self._station_z() is None:
            return False
        if tool is None:
            return not self.uncalibrated_tools()
        return self.tools[tool].calibrated()

    def get_status(self, eventtime):
        tool, reason = self._current_tool_or_none(eventtime)
        return {'current_tool': -1 if tool is None else tool,
                'state_ok': tool is not None,
                'state_reason': reason,
                'calibrated_tools': [tool_object.index
                                     for tool_object in self.tools
                                     if tool_object.calibrated()],
                'station_z': self._station_z(),
                # True when every tool and the station are calibrated, i.e.
                # a print's Z frame can be established for any tool.
                'print_offset_ready': self.print_offset_ready(),
                # Tools currently sitting in their docks (dock switch
                # pressed). A tool is available for a print when it is
                # docked or is the mounted one (_FF_PREFLIGHT).
                'docked_tools': [i for i in range(EXTRUDER_COUNT)
                                 if self._in_location(i, eventtime)],
                # Tool whose clog sensor is enabled (-1 = none) and that
                # sensor's object name.
                'runout_armed': self.armed_tool,
                'runout_sensors': self._armed_sensors()}


def load_config(config):
    return FFToolchange(config)
