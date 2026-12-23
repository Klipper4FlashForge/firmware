"""A pin change right after a tool change reaches the MCU in time, although
klippy goes on to read the file's next moves: see tools/stall-sim/pin.py.

Run explicitly, with the simulator environment prepared as for
test_print_start_stall.py.
"""
import os
import subprocess

import pytest

from lib.paths import ROOT

pytestmark = pytest.mark.simulator
PYTHON = os.environ.get('CREATOR5_SIM_PYTHON',
                        str(ROOT / 'work/creator5-sim/venv/bin/python3.12'))


@pytest.fixture(scope='module')
def verdicts():
    result = subprocess.run(
        [PYTHON, str(ROOT / 'tools/stall-sim/pin.py')],
        capture_output=True, text=True, timeout=300)
    lines = [line.split(': ', 1) for line in result.stdout.splitlines()
             if ': ok' in line or ': FAILED' in line]
    assert len(lines) == 2, result.stdout + result.stderr
    return dict(lines)


def test_the_change_is_sent_in_time(verdicts):
    assert verdicts['patched'].startswith('ok'), verdicts['patched']


def test_the_unpatched_fork_sends_it_late(verdicts):
    """The control: the harness has to be able to show the delay."""
    assert 'before due' in verdicts['unpatched'], verdicts['unpatched']
    assert verdicts['unpatched'].startswith('FAILED'), verdicts['unpatched']
