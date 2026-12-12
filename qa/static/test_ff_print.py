"""Creator 5 print-file metadata tests."""

import builtins
import importlib.util
import io

import pytest

from lib.paths import ROOT


MODULE = (ROOT / "pkgs" / "klipper" / "payload" / "klipper" /
          "klippy" / "extras" / "ff_print.py")


def _load_module():
    spec = importlib.util.spec_from_file_location("ff_print_test", MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_automatic_prime_tower_brim_is_resolved_from_moves(tmp_path):
    gcode = tmp_path / "automatic-brim.gcode"
    gcode.write_text(
        """T0
;TYPE:Prime tower
G1 X9.645 Y195.626
G1 X37.645
G1 Y222.646
G1 X9.645
G1 Y195.626
; WIPE_TOWER_BRIM_START
G1 X9.199 Y195.180
G1 X38.091
G1 Y223.092
G1 X7.413 Y193.394
G1 X39.877
G1 Y224.878
G1 X7.413
G1 Y193.394
; WIPE_TOWER_BRIM_END
; wipe_tower_x = 16.4744
; wipe_tower_y = 221.74
; prime_tower_width = 28
; prime_tower_brim_width = -1
; wipe_tower_rotation_angle = 0
""",
        encoding="utf-8")

    metadata = _load_module()._parse_metadata(str(gcode))

    assert metadata["prime_tower_brim"] == pytest.approx(2.232)
    assert metadata["prime_tower_outer_min_x"] == pytest.approx(7.413)
    assert metadata["prime_tower_outer_max_x"] == pytest.approx(39.877)
    assert metadata["prime_tower_outer_min_y"] == pytest.approx(193.394)
    assert metadata["prime_tower_outer_max_y"] == pytest.approx(224.878)


def _move_lines(size):
    line = "G1 X100.000 Y100.000 E0.01000\n"
    return line * (size // len(line) + 1)


TOWER_CONFIG = """; wipe_tower_x = 16.4744
; wipe_tower_y = 221.74
; prime_tower_width = 28
; prime_tower_brim_width = 5
; wipe_tower_rotation_angle = 0
"""

TOWER_OUTLINE = """;TYPE:Prime tower
G1 X20 Y220
G1 X48
G1 Y250
G1 X20
G1 Y220
; WIPE_TOWER_BRIM_START
; WIPE_TOWER_BRIM_END
"""


def _bytes_read(module, path):
    """Parse the file, counting what the parser takes off the disk."""
    total = [0]

    class Counting(io.FileIO):
        def readinto(self, buffer):
            count = super().readinto(buffer)
            total[0] += count or 0
            return count

        def read(self, size=-1):
            data = super().read(size)
            total[0] += len(data)
            return data

        def readall(self):
            data = super().readall()
            total[0] += len(data)
            return data

    module.open = lambda name, mode="r": io.BufferedReader(
        Counting(name, "r"))
    try:
        return module._parse_metadata(str(path)), total[0]
    finally:
        module.open = builtins.open


@pytest.mark.parametrize("enabled", ["0", "1"])
def test_parsing_reads_only_the_two_ends_of_a_large_file(tmp_path, enabled):
    module = _load_module()
    gcode = tmp_path / "large.gcode"
    gcode.write_text("T0\n" + _move_lines(4 * 1024 * 1024)
                     + "; enable_prime_tower = %s\n" % enabled + TOWER_CONFIG,
                     encoding="utf-8")

    _, count = _bytes_read(module, gcode)

    assert 0 < count <= module.HEAD_BYTES + module.TAIL_BYTES + 64 * 1024


def test_a_disabled_prime_tower_is_not_reported(tmp_path):
    gcode = tmp_path / "no-tower.gcode"
    gcode.write_text("T0\nG1 X1 Y1\n; enable_prime_tower = 0\n"
                     + TOWER_CONFIG, encoding="utf-8")

    metadata = _load_module()._parse_metadata(str(gcode))

    assert metadata == {"tool": 0}


def test_a_tower_outline_past_256_kb_is_measured(tmp_path):
    gcode = tmp_path / "late-tower.gcode"
    gcode.write_text("T0\n" + _move_lines(300 * 1024) + TOWER_OUTLINE
                     + _move_lines(1024 * 1024)
                     + "; enable_prime_tower = 1\n" + TOWER_CONFIG,
                     encoding="utf-8")

    metadata = _load_module()._parse_metadata(str(gcode))

    assert metadata["prime_tower_depth"] == pytest.approx(30)
    assert metadata["prime_tower_core_min_y"] == pytest.approx(220)


def test_a_tower_outline_past_the_head_leaves_only_the_settings(tmp_path):
    module = _load_module()
    gcode = tmp_path / "very-late-tower.gcode"
    gcode.write_text("T0\n" + _move_lines(module.HEAD_BYTES) + TOWER_OUTLINE
                     + _move_lines(1024 * 1024)
                     + "; enable_prime_tower = 1\n" + TOWER_CONFIG,
                     encoding="utf-8")

    metadata = module._parse_metadata(str(gcode))

    assert metadata["prime_tower_x"] == pytest.approx(16.4744)
    assert "prime_tower_depth" not in metadata
