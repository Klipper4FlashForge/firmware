"""Real klippy starts a print against a real-time MCU on a printer-sized CPU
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


def start_print(*options):
    result = subprocess.run(
        [PYTHON, str(ROOT / 'tools/stall-sim/run.py'), '--watch', '25',
         *options], capture_output=True, text=True, timeout=400)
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
