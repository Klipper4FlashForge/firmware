"""G28 with a tool on the carriage: dock it, keep a Z datum, never crawl.

THE BUG THIS EXISTS FOR. On a machine that had just lost power the reference
run went like this, five times, each attempt 10 mm higher than the last:

    T3 is mounted -- docking it before homing Z
    samll_safe_z_002 No trigger on probe after full movement
    Must home axis first: 21.000 -0.013 10.026 [0.000]   (x3)
    ... and the operator found T3 still on the carriage, Z still unreferenced,
    and ~5 cm of air between plate and nozzle.

The old wrapper was `G28.1 X Y / TOOLCHANGE_PARK / G28.1 Z`, which is right in
intent and wrong in one detail: the blind z_hop inside `G28 X Y` (10 mm up
before X/Y homing, so a nozzle cannot drag) ends with clear_homing_state("z").
From then on every move carrying a Z *word* is refused -- and gcode_move puts
the whole position in every G1, so the dock's X-only travel carries one. The
dock died, the macro aborted before `G28.1 Z`, and nothing in the log said so
beyond a warning the fork swallows.

WHAT IS PINNED HERE. The step order, and the fact that Z homing is only
reachable with a verified-empty carriage. A macro body is rendered in full
before any of it runs, so a check can only see what the *previous macro* did --
that is why the sequence is three macros and why each one is asserted
separately, with the state the printer would have at that point.

These tests render the real bodies from the shipped config with Klipper's own
substitutions. They do not move anything, so they cannot prove the dock works;
they prove it is impossible to reach Z homing with a tool mounted and
impossible to keep the old silent order.
"""
import configparser
import re

import jinja2
import pytest

from lib.paths import ROOT

pytestmark = pytest.mark.static

CONFIG = ROOT / "pkgs" / "klipper-config" / "payload" / "config"
TOOLCHANGE = CONFIG / "ff-toolchange.cfg"


class MacroError(Exception):
    """Stands in for Klipper's gcmd.error raised by action_raise_error."""


class Toolchanger:
    def __init__(self, current_tool=3, state_ok=True):
        self.current_tool = current_tool
        self.state_ok = state_ok
        self.state_reason = "dock sensor 3 disagrees with grab sensors"

    def get_status(self, eventtime):
        return {"current_tool": self.current_tool,
                "state_ok": self.state_ok,
                "state_reason": self.state_reason}


class Toolhead:
    def __init__(self, homed_axes, z):
        self.homed_axes = homed_axes
        self.position = [21.0, -0.013, z, 0.0]

    def get_status(self, eventtime):
        return {"homed_axes": self.homed_axes,
                "position": self.position}


class Printer:
    def __init__(self, toolchange, toolhead):
        self.ff_toolchange = toolchange
        self.toolhead = toolhead


@pytest.fixture(scope="module")
def bodies():
    """The macro bodies exactly as the printer parses them."""
    parser = configparser.RawConfigParser(strict=False)
    parser.optionxform = str
    parser.read(TOOLCHANGE)
    out = {}
    for name in ("gcode_macro G28", "gcode_macro _FF_DOCK_BEFORE_Z",
                 "gcode_macro _FF_HOME_Z_EMPTY"):
        assert parser.has_section(name), "%s missing from %s" % (name,
                                                                TOOLCHANGE)
        out[name.split()[1]] = parser.get(name, "gcode")
    return out


def render(bodies, macro, printer, rawparams=""):
    """Render one macro and return the commands it would run.

    Same delimiters as klippy/extras/gcode_macro.py: `{ ... }` is an
    expression, `{% ... %}` a block. Klipper calls `action_*` functions from
    inside those expressions, which is why they are in the context.
    """
    raised = []

    def raise_error(msg):
        raised.append(msg)
        raise MacroError(msg)

    env = jinja2.Environment('{%', '%}', '{', '}')
    template = env.from_string(bodies[macro])
    try:
        text = template.render(printer=printer, params={}, rawparams=rawparams,
                               action_raise_error=raise_error,
                               action_respond_info=lambda msg: "" )
    except MacroError:
        # Klipper renders the whole body before it runs anything, so a raise
        # anywhere in it means no command of this macro executes.
        return [], raised
    commands = []
    for line in text.splitlines():
        line = line.split(";")[0].strip()
        if line:
            commands.append(line)
    return commands, raised


def test_a_mounted_tool_docks_before_any_z_work(bodies):
    printer = Printer(Toolchanger(current_tool=3), Toolhead("", 10.026))
    commands, raised = render(bodies, "G28", printer)
    assert not raised
    assert commands == ["G28.1 X Y", "_FF_DOCK_BEFORE_Z"]


def test_the_dock_keeps_the_lifted_height_and_then_homes_z(bodies):
    # State after G28.1 X Y: X/Y referenced, Z cleared by the blind z_hop.
    printer = Printer(Toolchanger(current_tool=3), Toolhead("xy", 10.026))
    commands, raised = render(bodies, "_FF_DOCK_BEFORE_Z", printer)
    assert not raised
    assert commands == ["SET_KINEMATIC_POSITION Z=10.026",
                        "TOOLCHANGE_PARK",
                        "_FF_HOME_Z_EMPTY"]


def test_the_dock_refuses_to_start_without_xy(bodies):
    printer = Printer(Toolchanger(current_tool=3), Toolhead("", 10.026))
    _, raised = render(bodies, "_FF_DOCK_BEFORE_Z", printer)
    assert raised, "an unfinished X/Y home must stop the sequence"


def test_z_homing_is_unreachable_with_a_tool_still_mounted(bodies):
    printer = Printer(Toolchanger(current_tool=3), Toolhead("xy", 10.026))
    commands, raised = render(bodies, "_FF_HOME_Z_EMPTY", printer)
    assert raised, "homing Z with a nozzle on the carriage must raise"
    assert "G28.1 Z" not in commands


def test_z_homing_runs_once_the_carriage_is_empty(bodies):
    printer = Printer(Toolchanger(current_tool=-1), Toolhead("xy", 10.026))
    commands, raised = render(bodies, "_FF_HOME_Z_EMPTY", printer)
    assert not raised
    assert commands == ["G28.1 Z"]


def test_an_undockable_carriage_is_refused_before_any_motion(bodies):
    printer = Printer(Toolchanger(current_tool=3, state_ok=False),
                      Toolhead("", 10.026))
    commands, raised = render(bodies, "G28", printer)
    assert raised, "an unknown tool state must refuse Z homing outright"
    assert commands == []


def test_xy_only_homing_is_not_routed_through_the_dock(bodies):
    printer = Printer(Toolchanger(current_tool=3), Toolhead("", 10.026))
    commands, raised = render(bodies, "G28", printer, rawparams="X Y")
    assert not raised
    assert commands == ["G28.1 X Y"]


def test_the_step_order_cannot_regress_to_the_old_silent_sequence(bodies):
    dock = bodies["_FF_DOCK_BEFORE_Z"]
    assert re.search(r"TOOLCHANGE_PARK\s*\n\s*_FF_HOME_Z_EMPTY", dock), (
        "the dock must hand over to the Z-home step, so a failed dock can be "
        "detected before Z moves")
    assert "_FF_HOME_Z_EMPTY" not in bodies["G28"], (
        "G28 must not reach the Z step directly: the dock's outcome is only "
        "visible to the macro after it")
