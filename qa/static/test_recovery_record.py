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
