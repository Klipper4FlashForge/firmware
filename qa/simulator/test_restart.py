"""Klippy comes back from every kind of restart, against a real-time MCU and a
level-board tool that never returns: see tools/stall-sim/restart.py.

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
    """Every case in one run: they play side by side and share one build."""
    result = subprocess.run(
        [PYTHON, str(ROOT / 'tools/stall-sim/restart.py')],
        capture_output=True, text=True, timeout=300)
    lines = [line.split(': ', 1) for line in result.stdout.splitlines()
             if ': ok' in line or ': FAILED' in line]
    assert len(lines) == 5, result.stdout + result.stderr
    return dict(lines)


@pytest.mark.parametrize('case',
                         ['restart', 'changed', 'firmware', 'config-error'])
def test_klippy_comes_back(verdicts, case):
    assert verdicts[case].startswith('ok'), verdicts[case]


def test_the_unpatched_fork_does_not(verdicts):
    """The control: the harness has to be able to show the hang."""
    assert verdicts['unpatched'].startswith('FAILED'), verdicts['unpatched']
