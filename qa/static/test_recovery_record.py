"""ff_recovery's record file, and what RECOVER_PRINT refuses before it moves.

The real module, with Klipper's objects substituted. The recording and the
motion are qa/simulator/test_recovery.py's.
"""
import importlib.util
import json
import os
from types import SimpleNamespace

import pytest

from lib.paths import ROOT

pytestmark = pytest.mark.static

MODULE = (ROOT / "pkgs/klipper/payload/klipper/klippy/extras/ff_recovery.py")


class Refused(Exception):
    pass


@pytest.fixture(scope="module")
def module():
    spec = importlib.util.spec_from_file_location("anvil_ff_recovery", MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_newest_record_survives_a_restart(module, tmp_path):
    directory = str(tmp_path / "not" / "there")
    writer = module.RecordFile(directory)
    for n in range(5):
        writer.save({"schema": module.SCHEMA, "n": n})
    writer.close()

    assert module.RecordFile(directory).load()["n"] == 4
    assert os.listdir(directory) == ["print.json"]


def test_a_cleared_record_is_gone(module, tmp_path):
    writer = module.RecordFile(str(tmp_path))
    writer.save({"schema": module.SCHEMA})
    writer.clear()
    writer.close()

    assert module.RecordFile(str(tmp_path)).load() is None


@pytest.mark.parametrize("text", ["", "{", json.dumps({"schema": 0})])
def test_an_unreadable_record_is_no_record(module, tmp_path, text):
    (tmp_path / "print.json").write_text(text)

    assert module.RecordFile(str(tmp_path)).load() is None


@pytest.mark.parametrize("line, position, want", [
    ("G1 X2 E1 ; b", 25, True),     # its own line
    ("G1 X2 E1 ; b", 12, False),    # the position is another line's
    ("G1 X9 E1", 25, False),        # a macro's move
])
def test_a_sample_must_be_a_line_of_the_file(module, tmp_path, line, position,
                                             want):
    path = tmp_path / "a.gcode"
    path.write_text("G1 X1 E1 ;a\nG1 X2 E1 ; b\nG1 X3\n")

    assert module.ends_with_line(str(path), position, line) is want


@pytest.fixture
def recovery(module, tmp_path):
    path = tmp_path / "a.gcode"
    path.write_text("G1 X1\n")
    stat = path.stat()
    r = module.FFRecovery.__new__(module.FFRecovery)
    r.path = path
    r.state, r.mounted = "standby", (2, "")
    r.touching = False
    r.record = {"filename": "a.gcode", "path": str(path),
                "file": [stat.st_size, stat.st_mtime]}
    changer = SimpleNamespace(_current_tool_or_none=lambda: r.mounted)
    r._status = lambda name: {"state": r.state}
    r._object = lambda name: changer
    r.gcmd = SimpleNamespace(error=Refused)
    return r


def test_a_matching_print_is_accepted(recovery):
    assert recovery._check(recovery.gcmd) == (recovery.record, 2)


@pytest.mark.parametrize("spoil, why", [
    (lambda r: setattr(r, "record", None), "no interrupted print"),
    (lambda r: setattr(r, "state", "printing"), "is running"),
    (lambda r: setattr(r, "state", "paused"), "is running"),
    (lambda r: r.path.write_text("G1 X12345\n"), "has changed"),
    (lambda r: r.path.unlink(), "is gone"),
    (lambda r: setattr(r, "mounted", (None, "two heads")), "two heads"),
])
def test_what_cannot_be_recovered_is_refused(recovery, spoil, why):
    spoil(recovery)

    with pytest.raises(Refused, match=why):
        recovery._check(recovery.gcmd)


@pytest.mark.parametrize("command", ["RECOVER_PRINT_MOVE",
                                     "RECOVER_PRINT_RESUME"])
def test_nothing_goes_on_before_recover_print(recovery, command):
    with pytest.raises(Refused, match="Run RECOVER_PRINT first"):
        getattr(recovery, "cmd_" + command)(recovery.gcmd)


class Command:
    def __init__(self, **params):
        self.params = params

    def get_command_parameters(self):
        return self.params

    def get_float(self, name):
        return float(self.params[name])


class Heights:
    """FFRecovery between AFC and the record file, with both logged."""

    def __init__(self, module, tmp_path):
        self.log = []
        self.z = 10.
        self.tool = 0
        self.state = "printing"
        r = self.r = module.FFRecovery.__new__(module.FFRecovery)
        r.tracking, r.sampled, r.executed, r.urgent = True, [], None, False
        r.stopped = False
        r.saved = {"tool": 0, "file": [1, 1],
                   "gcode": {"last_position": [1, 2, 10., 0]}}
        r.afc = SimpleNamespace(in_toolchange=True)
        changer = SimpleNamespace(gcode_transform=self)
        r._object = lambda name: changer
        r._status = lambda name: {"state": self.state}
        r.move = SimpleNamespace(absolute_coord=True,
                                 base_position=[0, 0, 0, 0],
                                 last_position=[0, 0, 10., 0])
        r._moved = lambda gcmd: None
        r.toolhead = SimpleNamespace(
            get_position=lambda: [0, 0, self.z, 0])
        r.mcu = SimpleNamespace(estimated_print_time=lambda t: t)
        r.reactor = SimpleNamespace(monotonic=lambda: 0., pause=None)
        r.printer = SimpleNamespace(command_error=Refused)
        r.file = SimpleNamespace(
            save=lambda rec: self.log.append(("saved", rec.get("z"),
                                              rec.get("unsure"))),
            done=lambda: True, stale=False)

    def bed(self, z_amount, string="", wait_moves=False):
        self.z = z_amount
        self.log.append(("bed", z_amount))

    def file_move(self, **params):
        del self.log[:]
        self.r._watch(lambda gcmd: self.log.append(("move",)))(
            Command(**params))
        return self.log


UNSURE = ("saved", None, True)


def test_the_lift_is_recorded_after_it_and_unsure_before_the_return(
        module, tmp_path):
    h = Heights(module, tmp_path)

    h.r._watch_lift(h.bed)(12., "Tool_Unload quick pull", wait_moves=True)
    h.r._watch_return(lambda: h.bed(10.))()

    assert h.log == [("bed", 12.), ("saved", 12., False), UNSURE, ("bed", 10.)]


def test_the_return_makes_the_record_unsure_without_a_lift(module, tmp_path):
    h = Heights(module, tmp_path)

    h.r._watch_return(lambda: h.bed(10.))()

    assert h.log == [UNSURE, ("bed", 10.)]


@pytest.mark.parametrize("spoil", [
    lambda h: setattr(h, "state", "paused"),
    lambda h: h.r.saved.update(unsure=True),
    lambda h: setattr(h.r.afc, "in_toolchange", False),
])
def test_when_no_lifted_height_is_recorded(module, tmp_path, spoil):
    h = Heights(module, tmp_path)
    spoil(h)

    h.r._watch_lift(h.bed)(12., wait_moves=True)

    assert h.log == [("bed", 12.)]


@pytest.mark.parametrize("params", [{"Z": "9.6"}, {"X": "1", "Z": "0.2"}])
def test_a_move_below_the_record_waits_for_it_to_be_unsure(module, tmp_path,
                                                           params):
    assert Heights(module, tmp_path).file_move(**params) == [UNSURE, ("move",)]


@pytest.mark.parametrize("params", [{"X": "1"}, {"Z": "10"}, {"Z": "10.4"}])
def test_a_move_at_or_above_the_record_leaves_it(module, tmp_path, params):
    assert Heights(module, tmp_path).file_move(**params) == [("move",)]


def test_a_move_with_another_head_makes_the_record_unsure(module, tmp_path):
    h = Heights(module, tmp_path)
    h.tool = 1

    assert h.file_move(X="1") == [UNSURE, ("move",)]


def test_a_record_that_cannot_be_updated_stops_the_move(module, tmp_path):
    h = Heights(module, tmp_path)
    h.r.file.stale = True

    with pytest.raises(Refused, match="power-loss record"):
        h.file_move(Z="1")
    assert ("move",) not in h.log


def test_a_write_that_fails_leaves_no_record(module, tmp_path):
    writer = module.RecordFile(str(tmp_path))
    writer.save({"schema": module.SCHEMA})
    writer.save({"schema": module.SCHEMA, "bad": object()})
    writer.close()

    assert module.RecordFile(str(tmp_path)).load() is None
