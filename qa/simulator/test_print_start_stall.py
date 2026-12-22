"""Real klippy prints against a real-time MCU on a printer-sized CPU
budget, and has to survive it: see tools/stall-sim/run.py.

Run explicitly with the simulator environment prepared (the venv and klipper
tree of tools/creator5-sim, gcc and make).
"""
import os
import subprocess

import pytest

from lib.paths import ROOT

pytestmark = pytest.mark.simulator
PYTHON = os.environ.get('CREATOR5_SIM_PYTHON',
                        str(ROOT / 'work/creator5-sim/venv/bin/python3.12'))


def simulate(*options):
    return subprocess.run(
        [PYTHON, str(ROOT / 'tools/stall-sim/run.py'), *options],
        capture_output=True, text=True, timeout=400)


def start_print(*options):
    result = simulate('--watch', '25', *options)
    # Without the parse the print never started, and survival means nothing.
    assert 'stallsim: parse took' in result.stdout, result.stdout + result.stderr
    return result


@pytest.mark.parametrize('options', [
    ['--size-mb', '32'],
    ['--size-mb', '32', '--tower'],
    ['--size-mb', '100', '--tower'],
], ids=['32MB', '32MB-tower', '100MB-tower'])
def test_the_mcu_survives_starting_a_large_print(options):
    result = start_print(*options)

    assert result.returncode == 0, result.stdout + result.stderr


def test_the_simulation_catches_a_reactor_blocked_past_a_clock_wrap():
    """The control: without it, a sim that cannot fail would pass the above."""
    result = start_print('--size-mb', '1', '--block', '9')

    assert result.returncode == 1, result.stdout + result.stderr
    assert 'Resetting prediction variance' in result.stdout


def test_cancelling_an_object_does_not_flood_the_mcu_with_its_fan_changes():
    result = simulate('--cancel-after', '15', '--watch', '60')

    assert result.returncode == 0, result.stdout + result.stderr
    assert 'file read to the end: yes' in result.stdout, result.stdout
    # The shutdown this prevents is intermittent; the flood behind it is not.
    queued = int(result.stdout.split(
        'fan updates queued after the cancel: ')[1].split()[0])
    assert queued < 10, result.stdout


# 2.1% is what the T0 section of the stalled print cost here against the
# printer: docs/notes/54-toolchange-resume-stall.md.
TOOLCHANGES = ['--resume', 'toolchange', '--cpu', '2.1', '--watch', '48']


def test_the_mcu_survives_short_moves_right_after_a_toolchange():
    result = simulate(*TOOLCHANGES)

    assert result.returncode == 0, result.stdout + result.stderr
    assert 'least step margin: ?' not in result.stdout, result.stdout


def test_the_toolchange_stall_is_back_without_the_klipper_patch():
    """The control, and the answer to whether a new pin still needs it."""
    result = simulate(*TOOLCHANGES, '--unpatched')

    assert result.returncode == 1, result.stdout + result.stderr
    assert 'Timer too close' in result.stdout, result.stdout
