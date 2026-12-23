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


def cancel_object(*options):
    result = simulate('--cancel-after', '15', '--watch', '150', *options)
    queued = int(result.stdout.split(
        'fan updates queued after the cancel: ')[1].split()[0])
    return result, queued


def test_cancelling_an_object_does_not_flood_the_mcu_with_its_fan_changes():
    result, queued = cancel_object()

    assert result.returncode == 0, result.stdout + result.stderr
    assert 'file read to the end: yes' in result.stdout, result.stdout
    # The shutdown this prevents is intermittent; the flood behind it is not.
    assert queued < 10, result.stdout


def test_the_simulation_counts_the_flood_of_an_unheld_fan():
    """The control: the count above is of fan changes that would be sent."""
    result, queued = cancel_object('--no-fan-hold')

    assert queued > 100, result.stdout + result.stderr
