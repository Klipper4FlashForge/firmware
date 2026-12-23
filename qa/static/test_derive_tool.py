"""Mounted-tool derivation: dock sensors AND per-tool lock switches.

`extruder_pos1..4` says "head N is in its dock", `extruder_grab1..4` says
"head N is locked on the carriage". The vendor API collapsed the second group
into a bare OR (`getGrabSensorStatus` ignores its tool index), which made a
head that is simply not installed indistinguishable from the one on the
carriage -- on 11.12.2026 that refused a T2-only job with
"a tool is grabbed but 2 docks are empty (T0,T2)".

These tests pin the derivation for every sensor combination that can occur.
They drive `_derive_current_tool` with stubbed switches; no hardware.
"""
import importlib.util

import pytest

from lib.paths import ROOT

pytestmark = pytest.mark.static

MODULE = (ROOT / "pkgs" / "klipper" / "payload" / "klipper" / "klippy" /
          "extras" / "ff_toolchange.py")


@pytest.fixture
def tc(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "anvil_ff_toolchange_derive", MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    obj = module.FFToolchange.__new__(module.FFToolchange)
    obj.dock_sensors = ["extruder_pos%d" % (i + 1)
                        for i in range(module.EXTRUDER_COUNT)]
    obj.grab_sensors = ["extruder_grab%d" % (i + 1)
                        for i in range(module.EXTRUDER_COUNT)]
    obj.release_macro = "FF_MOTOR_RELEASE"
    obj.tools = []
    obj.armed_tool = -1
    obj.runout_switch = []
    obj.runout_motion = []
    obj._station_z = lambda: None
    state = {"docks": [True] * module.EXTRUDER_COUNT,
             "grabs": [False] * module.EXTRUDER_COUNT}

    def sensor(name, eventtime=None):
        if name.startswith("extruder_pos"):
            return state["docks"][int(name[len("extruder_pos"):]) - 1]
        return state["grabs"][int(name[len("extruder_grab"):]) - 1]

    monkeypatch.setattr(obj, "_sensor", sensor)
    return module, obj, state


def test_all_docked_nothing_mounted(tc):
    module, obj, state = tc
    tool, reason = obj._derive_current_tool()
    assert tool == -1
    assert "all docks occupied" in reason
    assert obj.get_status(0)["state_ok"] is True


def test_mounted_head_is_named_by_its_lock_switch(tc):
    module, obj, state = tc
    state["docks"][1] = False        # T1 out of its dock
    state["grabs"][1] = True         # ... and locked on the carriage
    tool, reason = obj._derive_current_tool()
    assert tool == 1
    assert "locked on the carriage" in reason
    assert "not installed" not in reason


def test_absent_head_does_not_hide_the_mounted_one(tc):
    """The 11.12.2026 case: T0 unaccounted for, T2 on the carriage."""
    module, obj, state = tc
    state["docks"][0] = False        # T0 dock empty, no lock switch
    state["docks"][2] = False        # T2 grabbed for the job
    state["grabs"][2] = True
    tool, reason = obj._derive_current_tool()
    assert tool == 2
    assert "T0" in reason and "not installed" in reason
    status = obj.get_status(0)
    assert status["state_ok"] is True
    assert status["current_tool"] == 2
    assert status["docked_tools"] == [1, 3]


def test_part_populated_machine_is_valid(tc):
    """Two heads out of the machine, nothing mounted: legal, not an error."""
    module, obj, state = tc
    state["docks"][0] = False
    state["docks"][3] = False
    tool, reason = obj._derive_current_tool()
    assert tool == -1
    assert "T0,T3 not in the machine" in reason


def test_locked_and_docked_is_impossible(tc):
    """Mid-change restart: the carriage is mated with a head still in its dock."""
    module, obj, state = tc
    state["grabs"][2] = True         # dock sensor still pressed
    with pytest.raises(module.FFToolchangeError) as err:
        obj._derive_current_tool()
    assert "sensor state is impossible" in str(err.value)
    assert "T2" in str(err.value)
    assert obj.get_status(0)["state_ok"] is False


def test_two_lock_switches_is_impossible(tc):
    module, obj, state = tc
    state["docks"][0] = False
    state["grabs"][0] = True
    state["grabs"][2] = True
    with pytest.raises(module.FFToolchangeError) as err:
        obj._derive_current_tool()
    assert "2 heads read as locked" in str(err.value)


def test_no_lock_switches_falls_back_to_the_or(tc, monkeypatch):
    """A machine with only the vendor OR must keep the old, stricter answer."""
    module, obj, state = tc
    obj.grab_sensors = ["extruder_grab"]
    monkeypatch.setattr(obj, "_grab_sensor",
                        lambda eventtime=None: True)
    state["docks"][0] = False
    state["docks"][2] = False
    with pytest.raises(module.FFToolchangeError) as err:
        obj._derive_current_tool()
    assert "cannot identify the mounted tool" in str(err.value)
    state["docks"][2] = True
    tool, reason = obj._derive_current_tool()
    assert tool == 0
    assert "out of its dock and grabbed" in reason


def test_ready_hook_restores_frame_and_arms_the_mounted_tool(tc, monkeypatch):
    """The ready hook must leave Z=0 at the bed whenever a head is mounted.

    At klippy:ready every switch reads RELEASED until the MCU's buttons ack
    arrives, so this also has to run again a moment later; here the state is
    already known and the hook must apply the frame and arm T2's clog sensor.
    """
    module, obj, state = tc
    applied = []
    monkeypatch.setattr(obj, "restore_tool_frame",
                        lambda gcmd=None: applied.append("frame") or True)
    monkeypatch.setattr(obj, "_arm_runout",
                        lambda tool, reset=True: applied.append(("arm", tool)))
    monkeypatch.setattr(obj, "_disarm_runout",
                        lambda: applied.append("disarm"))

    # Bare carriage, all heads docked.
    assert obj._restore_carriage_state() is True
    assert applied == ["frame", "disarm"]

    applied.clear()
    state["docks"][0] = False
    state["docks"][2] = False
    state["grabs"][2] = True
    assert obj._restore_carriage_state() is True
    assert applied == ["frame", ("arm", 2)]


def test_ready_hook_reports_unknown_state_as_not_ready(tc, monkeypatch):
    module, obj, state = tc
    monkeypatch.setattr(obj, "restore_tool_frame", lambda gcmd=None: True)
    # A state the sensors cannot explain must ask for a retry, not a frame.
    monkeypatch.setattr(obj, "_current_tool_or_none",
                        lambda eventtime=None: (None, "boom"))
    assert obj._restore_carriage_state() is False


def test_the_late_look_leaves_a_tool_change_alone(tc, monkeypatch):
    """The change moves in machine coordinates; a frame would shift the dock."""
    module, obj, state = tc
    state["docks"][1], state["grabs"][1] = False, True
    frames = []
    monkeypatch.setattr(obj, "_set_tool_frame", frames.append)
    monkeypatch.setattr(obj, "_arm_runout", lambda tool, reset: None)
    obj.printer = type("P", (), {"lookup_object": lambda *a: None})()
    obj.reactor = type("R", (), {"NEVER": 9e99})()

    obj.changing = True
    obj._late_carriage_state(0.)
    assert frames == []

    obj.changing = False
    obj._late_carriage_state(0.)
    assert frames == [1]
