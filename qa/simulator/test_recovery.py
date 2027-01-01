"""An interrupted print is recorded and carried on.

test_a_killed_print_*: klippy is killed in a print against a real-time MCU,
see tools/stall-sim/recover.py. test_the_toolchanger_*: the recovery's motion
with the real toolchanger, AFC and shipped macros, in creator5-sim.

Run explicitly, with the simulator environment prepared as for
test_print_start_stall.py.
"""
import os
import subprocess

import pytest

from lib.paths import ROOT
from test_creator5 import run

pytestmark = pytest.mark.simulator
PYTHON = os.environ.get('CREATOR5_SIM_PYTHON',
                        str(ROOT / 'work/creator5-sim/venv/bin/python3.12'))
# T2's frame, a print offset and a babystep over the file's X192 Y97 Z30.
STOPPED_AT = [192.2, 96.8, 30 + .04 + .08 + .05]
LIFT = 10


@pytest.fixture(scope='module')
def verdicts():
    result = subprocess.run(
        [PYTHON, str(ROOT / 'tools/stall-sim/recover.py')],
        capture_output=True, text=True, timeout=300)
    lines = [line.split(': ', 1) for line in result.stdout.splitlines()
             if ': ok' in line or ': FAILED' in line]
    assert len(lines) == 5, result.stdout + result.stderr
    return dict(lines)


@pytest.mark.parametrize('case', ['cut', 'shutdown', 'macro', 'layers', 'cancelled'])
def test_a_killed_print_carries_on_from_its_record(verdicts, case):
    assert verdicts[case].startswith('ok'), verdicts[case]


@pytest.mark.parametrize('scene, grabs, above', [
    ('recover', [], 0), ('recover-other-head', [2], 0),
    ('recover-no-head', [2], 0), ('recover-tall', [2], 25),
    ('recover-auto', [2], 0)])
def test_the_toolchanger_returns_to_the_point_it_stopped_at(scene, grabs,
                                                            above):
    trace = run(scene, scenario=scene)
    assert trace['summary']['errors'] == []
    assert trace['dock_warnings'] == []
    assert trace['checks'][-1]['passed']
    cut = next(e for e in trace['events'] if e['kind'] == 'power_cut')
    after = [e for e in trace['events'] if e['time'] >= cut['time']]
    # Z is never homed with a part on the bed.
    assert [e['axes'] for e in after if e['kind'] == 'home'] == ['xy']
    assert [e['mounted'] for e in after if e['kind'] == 'lock'
            and e['action'] == 'GRAB'] == grabs

    moves = trace['motion_commands']
    lifted = STOPPED_AT[2] + above + LIFT
    first = next(i for i, m in enumerate(moves)
                 if m['end'][2] == pytest.approx(lifted))
    assert moves[-1]['end'][:3] == pytest.approx(STOPPED_AT)
    for move in moves[first:]:
        if move['start'][:2] == pytest.approx(move['end'][:2]):
            continue
        # Travel clears everything printed, also on the way to and from the
        # chute after the touch.
        assert move['end'][2] >= lifted - 1e-6, move


def test_the_toolchanger_docks_the_head_when_the_owner_gives_up():
    trace = run('discard', scenario='recover-discard')
    assert trace['summary']['errors'] == []
    assert trace['summary']['mounted'] is None


def test_the_height_is_recorded_lifted_and_unsure_before_the_return():
    trace = run('record', scenario='recover-record')
    assert trace['summary']['errors'] == []
    lifted, back = [e for e in trace['events'] if e['kind'] == 'record']
    assert lifted['unsure'] is False and lifted['z'] == lifted['bed']
    assert lifted['z'] > 31                  # [AFC] z_hop above the print
    assert back['unsure'] is True and back['z'] is None
    assert back['bed'] >= lifted['z'] - 1e-6  # written before the bed came down
