"""Integration scenarios using real pinned Klipper, AFC and shipped macros.

Run explicitly with the simulator environment prepared; hardware observations
are modeled, so these checks prove software sequencing, not physical safety.
"""
import json
import os
import subprocess
import tempfile

import pytest

from lib.paths import ROOT

pytestmark = pytest.mark.simulator
SIM = ROOT / 'tools/creator5-sim'
PYTHON = os.environ.get('CREATOR5_SIM_PYTHON',
                        str(ROOT / 'work/creator5-sim/venv/bin/python3.12'))


def run(name, *options, scenario='swap', success=True):
    with tempfile.TemporaryDirectory(prefix='creator5-sim-qa-') as output:
        result = subprocess.run([PYTHON, str(SIM / 'run.py'), '--scenario', scenario,
                                 '--output', output, *options],
                                capture_output=True, text=True, timeout=90)
        assert (result.returncode == 0) == success, result.stdout + result.stderr
        from pathlib import Path
        traces = json.loads((Path(output) / 'traces.json').read_text())
        assert (Path(output) / 'replay.html').exists()
        return traces[scenario]


def test_all_heads_swap_and_restore_nozzle_position():
    trace = run('warm')
    assert [check['tool'] for check in trace['checks']] == [0, 1, 2, 3, 0]
    assert all(check['passed'] for check in trace['checks'])
    assert trace['summary']['mounted'] == 0
    assert trace['summary']['errors'] == []
    locks = [event for event in trace['events'] if event['kind'] == 'lock']
    assert sum(event['action'] == 'GRAB' for event in locks) == 5
    assert sum(event['action'] == 'RELEASE' for event in locks) == 4
    # Every head change executes actual planned travel and modeled actuation.
    assert len(trace['moves']) > 30


def test_every_directed_head_pair_restores_position():
    trace = run('all-pairs', scenario='all-pairs')
    tools = [c['tool'] for c in trace['checks']]
    assert set(zip(tools, tools[1:])) == {(a, b) for a in range(4)
                                       for b in range(4) if a != b}
    assert all(check['passed'] for check in trace['checks'])
    assert trace['summary']['checks'] == 13
    swaps = [op for op in trace['operations'] if op['kind'] == 'swap']
    assert len(swaps) == trace['summary']['swap_count'] == 12
    assert set((op['from_tool'], op['to_tool']) for op in swaps) == set(zip(tools, tools[1:]))
    for op in swaps:
        assert op['duration'] == pytest.approx(op['end'] - op['start'])
        assert 0 < op['afc_tool_swap_seconds'] < op['duration']
        assert op['duration'] == pytest.approx(op['release_seconds'] +
                                              op['grab_seconds'] + op['other_seconds'])
    assert trace['summary']['mean_swap_seconds'] == pytest.approx(
        sum(op['duration'] for op in swaps) / 12)


def test_production_motor_timing_and_empty_e2_pickup():
    trace = run('pickup-e2', scenario='pickup-e2')
    assert trace['model']['motor_mode'] == 'production'
    assert trace['summary']['swap_count'] == 0
    assert trace['summary']['mean_swap_seconds'] is None
    op, = trace['operations']
    assert (op['kind'], op['from_tool'], op['to_tool']) == ('pickup', None, 2)
    assert op['release_seconds'] == 0
    assert 0 < op['afc_tool_swap_seconds'] < op['duration']
    lock, lock2 = trace['motor_moves']
    assert lock['distance'] == pytest.approx(.07)
    assert lock['duration'] == pytest.approx(.07 / .25 + .25 / 1.875)
    assert lock['accel'] == 1.875
    assert lock2['accel'] == 1.25
    assert lock2['distance'] == pytest.approx(.03)
    assert lock2['duration'] == pytest.approx(.03 / .02 + .02 / 1.25)
    # Second lock movement runs concurrently with the carriage retreat.
    assert any(m['time'] < lock2['time'] + lock2['duration'] and
               m['time'] >= lock2['time'] for m in trace['moves'])


def test_cold_head_heats_in_its_dock_before_the_carriage_takes_it():
    trace = run('cold', '--temperature', '25', scenario='heating')
    waits = [event for event in trace['events']
             if event['kind'] == 'wait' and event['reason'].startswith('heating')]
    assert waits and sum(event['duration'] for event in waits) > 50
    assert all(wait['mounted'] is None for wait in waits)
    for wait in waits:
        preceding = [m for m in trace['moves'] if m['time'] < wait['start']]
        if not preceding:  # the first pickup, from where the scene starts
            continue
        move = preceding[-1]
        length = (move['start_v'] + move['cruise_v']) * move['accel_t'] / 2
        length += move['cruise_v'] * move['cruise_t']
        end_v = move['cruise_v'] - move['accel'] * move['decel_t']
        length += (move['cruise_v'] + end_v) * move['decel_t'] / 2
        endpoint = [v + r * length for v, r in zip(move['start'], move['direction'])]
        assert endpoint[0] == pytest.approx(250)
    assert all(c['passed'] for c in trace['checks'])


def test_afc_mapping_and_same_head_selection():
    trace = run('mapping', scenario='mapping')
    assert [check['tool'] for check in trace['checks']] == [2, 2, 1]
    locks = [e for e in trace['events'] if e['kind'] == 'lock' and e['action'] == 'GRAB']
    assert len(locks) == 2


def test_missing_grab_sensor_prevents_lock_and_return():
    trace = run('missing-grab', '--fail-grab', '1', success=False)
    assert trace['summary']['errors']
    assert any('grab sensor' in error for error in trace['summary']['errors'])
    assert trace['summary']['mounted'] is None
    assert not any(e['kind'] == 'lock' and e.get('action') == 'GRAB'
                   and e.get('mounted') == 1 for e in trace['events'])
    assert [check['tool'] for check in trace['checks']] == [0]


def test_failed_unlock_leaves_head_at_dock():
    trace = run('unlock-failure', '--fail-unlock', success=False)
    assert trace['summary']['mounted'] == 0
    assert trace['summary']['errors']
    assert any('release failed' in error for error in trace['summary']['errors'])
    assert not any(e['kind'] == 'lock' and e.get('action') == 'GRAB'
                   and e.get('mounted') == 1 for e in trace['events'])


@pytest.mark.parametrize('x', [240, 245, 280])
@pytest.mark.parametrize('relative', [False, True])
def test_brush_leaves_negative_z_and_restores_print_state(x, relative):
    trace = run('brush', scenario=f'brush-{x}-{relative}')
    brush, = trace['brush_runs']
    commands = brush['commands']
    assert min(c['end'][2] for c in commands) == pytest.approx(-.5)
    assert trace['model']['travel_limits'][2] == [-10., 270.]
    assert trace['brush_warnings'] == []
    # Once on the rubber, all four exits are vertical; XY resumes at Z5.
    low = next(i for i, c in enumerate(commands) if c['end'][2] == -.5)
    assert [c['end'][0] for c in commands[low+1:low+5]] == [271, 264, 271, 264]
    exits = commands[low+5:low+9]
    assert [c['end'][2] for c in exits] == [0, 1, 3, 5]
    assert all(c['end'][:2] == c['start'][:2] for c in exits)
    assert commands[-1]['end'][:3] == [x, 150, 10]
    for key in ['absolute_coordinates', 'absolute_extrude', 'speed',
                'speed_factor', 'extrude_factor', 'homing_origin']:
        assert brush['after'][key] == brush['before'][key]
    # Explicit staged return restores XYZ before RESTORE restores modes.
    assert brush['after']['gcode_position'][:3] == [x, 150, 10]
    assert all(c['passed'] for c in trace['checks'])


def test_brush_clearance_accounts_for_active_tool_offset():
    trace = run('offset-brush', scenario='brush-offset')
    assert trace['brush_warnings'] == []
    y_moves = [c for c in trace['brush_runs'][0]['commands'] if c['start'][1] != c['end'][1]]
    assert y_moves
    assert all(max(c['start'][0], c['end'][0]) <= 245 + 1e-6 for c in y_moves)
    assert min(c['end'][2] for c in trace['brush_runs'][0]['commands']) == pytest.approx(-.44)
    assert all(c['passed'] for c in trace['checks'])


def test_brush_preserves_hardware_upper_limit():
    trace = run('brush-too-high', scenario='brush-too-high')
    assert trace['verified'] and trace['expected_error'] == 'Move out of range'
    assert any('Move out of range' in e for e in trace['summary']['errors'])
    assert trace['brush_runs'][0]['commands'] == []


def test_whole_catalog_is_published_in_one_replay():
    with tempfile.TemporaryDirectory(prefix='creator5-sim-catalog-') as output:
        result = subprocess.run([PYTHON, str(SIM / 'run.py'), '--output', output],
                                capture_output=True, text=True, timeout=90)
        assert result.returncode == 0, result.stdout + result.stderr
        from pathlib import Path
        folder = Path(output)
        traces = json.loads((folder / 'traces.json').read_text())
        assert len(traces) == 16
        assert not any('baseline' in name or name == 'faster' for name in traces)
        assert 'all-pairs' not in traces
        assert 'all-pairs-trajectory' in traces
        assert all(trace['verified'] for trace in traces.values())
        assert not traces['brush-offset']['brush_warnings']
        assert traces['heating']['model']['initial_temperature'] == 25
        assert all(traces[name]['expected_error'] for name in
                   ['missing-grab', 'failed-unlock', 'brush-too-high'])
        assert set(p.name for p in folder.iterdir()) == {'traces.json', 'selections.csv', 'replay.html'}
        cached = dict(traces, faster=traces['swap'], obsolete_replay=traces['swap'])
        (folder / 'traces.json').write_text(json.dumps(cached))
        # Updating a scene preserves the catalog in the same replay file.
        result = subprocess.run([PYTHON, str(SIM / 'run.py'), '--output', output,
                                 '--scenario', 'swap', '--withdrawal-speed', '10'],
                                capture_output=True, text=True, timeout=90)
        assert result.returncode == 0, result.stdout + result.stderr
        updated = json.loads((folder / 'traces.json').read_text())
        assert updated.keys() == traces.keys()
        assert updated['brush'] == traces['brush']
        assert updated['swap']['summary']['duration'] > traces['swap']['summary']['duration']


@pytest.mark.parametrize('z', [1, 100])
def test_brush_returns_xy_at_clearance_then_lowers_z(z):
    trace = run('brush-height', scenario=f'brush-z{z}')
    brush, = trace['brush_runs']
    commands = brush['commands']
    assert all(not (abs(c['end'][2] - c['start'][2]) > 1e-6 and
                    any(abs(c['end'][i] - c['start'][i]) > 1e-6 for i in (0, 1)))
               for c in commands)
    raise_z, return_y, return_x, lower_z = commands[-4:]
    assert raise_z['start'][:2] == raise_z['end'][:2]
    assert raise_z['end'][2] == pytest.approx(z + 5)
    assert return_y['start'][2] == return_y['end'][2] == z + 5
    assert return_y['start'][0] == return_y['end'][0] == 245
    assert return_y['end'][1] == 150
    assert return_x['start'][2] == return_x['end'][2] == z + 5
    assert return_x['start'][1] == return_x['end'][1] == 150
    assert return_x['end'][0] == 280
    assert lower_z['start'][:2] == lower_z['end'][:2] == [280, 150]
    assert lower_z['end'][2] == z
    # Verify the planned trajectory too, not just individual G1 commands:
    # no brush trajectory segment has both a Z and an XY component.
    movements = [m for m in trace['moves'] if m['phase'] == 'brush']
    assert movements
    assert all(not (abs(m['direction'][2]) > 1e-6 and
                    any(abs(m['direction'][i]) > 1e-6 for i in (0, 1)))
               for m in movements)
    xy, descent = movements[-2:]
    assert descent['time'] >= xy['time'] + xy['accel_t'] + xy['cruise_t'] + xy['decel_t'] - 1e-6
    assert xy['cruise_v'] - xy['accel'] * xy['decel_t'] == pytest.approx(0)
    assert descent['start_v'] == pytest.approx(0)
    assert brush['after']['gcode_position'][:3] == [280, 150, z]
    assert all(c['passed'] for c in trace['checks'])


@pytest.mark.parametrize('x', [150, 280])
def test_optimized_brush_shortens_clear_travel_and_preserves_state(x):
    baseline = run('baseline', scenario=f'brush-{x}-baseline')
    optimized = run('optimized', scenario=f'brush-{x}-optimized')
    before, = baseline['brush_runs']
    after, = optimized['brush_runs']
    assert after['end'] - after['start'] < before['end'] - before['start'] - 1
    assert after['after'] == before['after']
    assert optimized['brush_warnings'] == []
    diagonals = [c for c in after['commands'] if c['start'][0] != c['end'][0]
                 and c['start'][1] != c['end'][1]]
    assert bool(diagonals) == (x <= 245)
    assert all(max(c['start'][0], c['end'][0]) <= 245 + 1e-6 and
               c['start'][2] == c['end'][2] for c in diagonals)
    # The rubber-contact strokes retain their original 100 mm/s feed.
    wipes = [c for c in after['commands'] if c['start'][2] == c['end'][2] == -.5]
    assert len(wipes) == 4
    assert all(c['speed'] == 100 for c in wipes)
    assert any(c['speed'] == 200 for c in after['commands'])


def test_demo_center_travel_has_explicit_feed_after_brush():
    trace = run('demo', scenario='brush-280-optimized')
    brush, = trace['brush_runs']
    assert brush['after']['speed'] == brush['before']['speed'] == 1234
    center = next(c for c in trace['motion_commands']
                  if c['start'][:3] == [280, 150, 10] and c['end'][:3] == [150, 150, 10])
    assert center['speed'] == 200


def end_speed(move):
    return move['cruise_v'] - move['accel'] * move['decel_t']


def test_dock_approach_turns_into_the_lane_without_stopping(tmp_path):
    overrides = tmp_path / 'corner.cfg'
    overrides.write_text('[ff_toolchange]\ncorner_radius: 0\n')
    corner = run('corner', '--overrides', str(overrides), scenario='t0-t3-trajectory')
    arc = run('arc', scenario='t0-t3-trajectory')
    assert arc['checks'][-1]['position'] == corner['checks'][-1]['position']
    x_safe = 250
    for phase, dock_y, start in [('release T0', 20, [150, 150]),
                                 ('grab T3', 260, [x_safe, 20])]:
        def into_lane(trace):
            moves = [m for m in trace['moves'] if m['phase'] == phase]
            return moves, next(i for i, m in enumerate(moves) if m['direction'][0] > 0
                               and m['start'][:2] == pytest.approx([x_safe, dock_y]))
        moves, lane = into_lane(arc)
        assert moves[0]['start'][:2] == start
        turn = moves[:lane]
        # A straight run, then the arc: all of it clear of the parked heads,
        # and at speed from one segment into the next.
        assert len(turn) > 5
        assert all(planned_endpoint(m)[0] <= x_safe + 1e-6 for m in turn)
        assert all(m['start'][2] == planned_endpoint(m)[2] for m in turn)
        assert all(end_speed(m) > 20 for m in turn)
        assert moves[lane]['start_v'] == pytest.approx(end_speed(turn[-1]))
        assert moves[lane]['start_v'] > 400
        # The control: a square corner all but stops there.
        moves, lane = into_lane(corner)
        assert moves[lane]['start_v'] < 40


def test_new_head_retracts_in_its_dock_and_primes_back_over_the_print():
    trace = run('retract', scenario='t0-t3-trajectory')
    # Pushing or pulling filament with the head standing still.
    filament = [c for c in trace['motion_commands']
                if c['start'][:3] == c['end'][:3] and c['start'][3] != c['end'][3]]
    dock = trace['model']['docks'][3]
    pull = [c for c in filament if c['start'][:2] == dock]
    assert [c['end'][3] - c['start'][3] for c in pull] == [pytest.approx(-.4)]
    # X150 Y150 in T3's frame.
    returned = [c for c in filament
                if c['start'][:2] == pytest.approx([150.3, 149.7])]
    assert [c['end'][3] - c['start'][3] for c in returned] == [pytest.approx(.4)]
    commands = trace['motion_commands']
    assert commands.index(pull[0]) < commands.index(returned[0])


def test_shorter_trajectory_handles_every_tool_pair():
    trace = run('all-pairs', scenario='all-pairs-trajectory')
    tools = [c['tool'] for c in trace['checks']]
    assert set(zip(tools, tools[1:])) == {(a,b) for a in range(4) for b in range(4) if a != b}
    assert all(c['passed'] for c in trace['checks'])
    assert trace['dock_warnings'] == []
    for c in trace['motion_commands']:
        if c['phase'].startswith(('release ', 'grab ')) and c['start'][1] != c['end'][1]:
            assert max(c['start'][0], c['end'][0]) <= 250 + 1e-6
            assert c['start'][2] == c['end'][2]


def test_t0_t3_outside_start_retracts_x_before_any_y():
    trace = run('outside-dock', scenario='t0-t3-outside')
    commands = [c for c in trace['motion_commands'] if c['phase'] == 'release T0']
    first = commands[0]
    assert first['start'][:2] == [280, 150]
    assert first['end'][:2] == [250, 150]
    assert trace['dock_warnings'] == []
    assert trace['checks'][-1]['position'][:3] == [280, 150, 10]


def test_guard_rejects_afc_return_through_occupied_t2_dock(tmp_path):
    overrides = tmp_path / 'overrides.cfg'
    overrides.write_text('''[gcode_macro MOTOR_STOP]
gcode:
    {% if printer.ff_toolchange.current_tool == 3 %}
        SIM_RAW_MOVE X=280.3 Y=149.7 SPEED=500
    {% endif %}
''')
    trace = run('outside-return', '--overrides', str(overrides),
                scenario='t0-t3-outside', success=False)
    # AFC may retry from its cached commanded coordinates while handling
    # the first rejection. Every attempt must be rejected before planning.
    assert trace['dock_warnings']
    violation = trace['dock_warnings'][0]
    assert violation['phase'] == 'toolchange / return'
    assert violation['start'][:2] == [250, 260]
    assert violation['end'][:2] == pytest.approx([280.3, 149.7])
    dock, = violation['crossed_docks']
    assert dock['tool'] == 2
    assert dock['y'] == 180
    assert dock['x'] == pytest.approx(271.97642792384405)
    assert not trace['verified']
    assert trace['checks'] == []
    assert not any(c['start'] == violation['start'] and c['end'] == violation['end']
                   for c in trace['motion_commands'])
    assert all(v['crossed_docks'][0]['tool'] == 2 for v in trace['dock_warnings'])


def test_outside_t0_t3_must_return_without_crossing_t2():
    trace = run('outside-return-regression', scenario='t0-t3-outside')
    assert trace['dock_warnings'] == []
    assert trace['checks'][-1]['position'][:3] == [280, 150, 10]
    commands = [c for c in trace['motion_commands'] if c['phase'] == 'toolchange / return'
                and c['start'][1] != c['end'][1]]
    assert commands
    assert all(max(c['start'][0], c['end'][0]) <= 250 + 1e-6 for c in commands)
    assert any(c['end'][:2] == pytest.approx([250, 149.7]) for c in commands)


def test_dock_shortcut_uses_machine_position_with_tool_offset():
    trace = run('boundary', scenario='dock-offset-boundary')
    commands = [c for c in trace['motion_commands'] if c['phase'] == 'release T3']
    first = commands[0]
    assert first['start'][0] == pytest.approx(250.2)
    assert first['end'][0] == 250
    assert first['start'][1] == first['end'][1]
    assert trace['dock_warnings'] == []
    assert trace['checks'][-1]['position'][:3] == pytest.approx([249.9, 150, 10])


def test_unsafe_dock_shortcut_is_rejected(tmp_path):
    overrides = tmp_path / 'overrides.cfg'
    overrides.write_text('[gcode_macro FF_MOTOR_RELEASE]\ngcode:\n    G1 X280 Y260 F30000\n')
    trace = run('unsafe-dock', '--async-unlock', '0', '--overrides', str(overrides),
                scenario='t0-t3-outside', success=False)
    assert not trace['verified']
    assert any('Unsafe dock move' in e for e in trace['summary']['errors'])
    assert trace['dock_warnings']
    assert not any(c['phase'] == 'release T0' and c['end'][:2] == [280, 260]
                   for c in trace['motion_commands'])


@pytest.mark.parametrize('flags,reason', [
    (['--fail-grab', '3'], 'grab sensor'), (['--fail-unlock'], 'release failed'),
])
def test_shorter_t0_t3_does_not_resume_after_hardware_failure(flags, reason):
    trace = run('fast-failure', *flags, scenario='t0-t3-trajectory', success=False)
    assert any(reason in e for e in trace['summary']['errors'])
    assert trace['checks'] == []
    assert not any(op['from_tool'] == 0 and op['to_tool'] == 3 and op['passed']
                   for op in trace['operations'])


def test_brush_below_zero_start_lifts_before_xy():
    trace = run('below-zero', scenario='brush-below-zero')
    brush, = trace['brush_runs']
    first = brush['commands'][0]
    assert first['start'][2] == -1
    assert first['end'][2] == 5
    assert first['start'][:2] == first['end'][:2]
    assert trace['brush_warnings'] == []


@pytest.mark.parametrize('scenario,override,reason', [
    ('brush', '[gcode_macro AFC_BRUSH]\ngcode:\n    G90\n    G1 X245 Y7 F12000\n',
     'unsafe_y_travel'),
    ('brush-240-False', '[gcode_macro AFC_BRUSH]\ngcode:\n    G90\n    G1 X265 Y7 F12000\n',
     'unsafe_y_travel'),
    ('brush-offset', '[gcode_macro AFC_BRUSH]\ngcode:\n    G90\n    G1 X245 F6000\n    G1 Y7 F12000\n',
     'unsafe_y_travel'),
    ('brush', '[gcode_macro AFC_BRUSH]\ngcode:\n    G90\n    G1 X200 Z5 F12000\n',
     'mixed_xy_z_travel'),
    ('brush', '[gcode_macro _AFC_BRUSH_RETURN]\ngcode:\n    G90\n    G1 X{params.X} Y{params.Y} F12000\n',
     'unsafe_y_travel'),
    ('brush-z1', '[gcode_macro _AFC_BRUSH_RETURN]\ngcode:\n    G90\n    G1 X240 Y{params.Y} Z{params.Z} F12000\n',
     'mixed_xy_z_travel'),
    ('brush', '[gcode_macro AFC_BRUSH]\ngcode:\n    G90\n    G1 Z-0.5\n    G1 X245 F12000\n',
     'low_clearance_xy_travel'),
])
def test_unsafe_brush_shortcut_fails_before_motion(tmp_path, scenario, override, reason):
    overrides = tmp_path / 'overrides.cfg'
    overrides.write_text(override)
    trace = run('unsafe', '--overrides', str(overrides), scenario=scenario, success=False)
    assert not trace['verified']
    assert any('Unsafe brush move: ' + reason in e for e in trace['summary']['errors'])
    rejected, = trace['brush_warnings']
    assert rejected['kind'] == reason
    # The simulator rejects the bad move before handing it to the planner.
    assert not any(c['start'] == rejected['start'] and c['end'] == rejected['end']
                   for c in trace['motion_commands'])


def planned_endpoint(move):
    end_v = move['cruise_v'] - move['accel'] * move['decel_t']
    distance = (move['start_v'] + move['cruise_v']) * move['accel_t'] / 2
    distance += move['cruise_v'] * move['cruise_t']
    distance += (move['cruise_v'] + end_v) * move['decel_t'] / 2
    return [v + r * distance for v, r in zip(move['start'], move['direction'])]


def assert_rubber_speed_limit(trace):
    # Conservatively cap a whole segment if any part intersects rubber.
    # The proposed profile deliberately finishes fast braking before entry.
    count = 0
    for move in trace['moves']:
        if not move['phase'].startswith(('grab ', 'release ')):
            continue
        if move['direction'][0] < 0 and move['mounted'] is None:
            continue  # empty-carriage withdrawal does not move a nozzle
        tool = int(move['phase'].split('T')[-1])
        dock_x, dock_y = trace['model']['docks'][tool]
        endpoint = planned_endpoint(move)
        if abs(move['start'][1] - dock_y) > 1e-6 or abs(endpoint[1] - dock_y) > 1e-6:
            continue
        lo, hi = sorted([move['start'][0], endpoint[0]])
        if hi > dock_x - trace['model']['contact_depth'] + 1e-6 and lo < dock_x - 1e-6:
            count += 1
            assert max(move['start_v'], move['cruise_v']) <= trace['model']['contact_speed'] + 1e-4, move
    assert count > 0


def test_soft_seating_limits_planned_speed_for_every_head():
    trace = run('soft-all', scenario='all-pairs-trajectory')
    # The values tuned on a printer, which the shipped config leaves alone.
    assert trace['model']['contact_speed'] == 20
    assert trace['model']['withdrawal_speed'] == 20
    assert trace['model']['contact_accel'] == 50
    assert not trace['model']['async_unlock']
    for motor in trace['motor_moves']:
        assert motor['accel'] == (1.875 if motor['distance'] < 0 or motor['distance'] > .05 else 1.25)
    assert_rubber_speed_limit(trace)
    assert all(c['passed'] for c in trace['checks'])
    # Seat before actuating either lock or unlock, at zero carriage velocity.
    locks = [e for e in trace['events'] if e['kind'] == 'lock' and e.get('action') in ('GRAB', 'RELEASE')]
    for event in locks:
        tool = int(event['phase'].split('T')[-1])
        dock_x, _ = trace['model']['docks'][tool]
        seats = [m for m in trace['moves'] if m['phase'] == event['phase']
                 and m['time'] <= event['time']
                 and m['direction'][0] > 0
                 and abs(planned_endpoint(m)[0] - dock_x) < 1e-4]
        seat = seats[-1]
        assert seat['cruise_v'] <= trace['model']['contact_speed'] + 1e-6
        assert seat['accel'] <= trace['model']['contact_accel'] + 1e-6
        assert seat['cruise_v'] - seat['accel'] * seat['decel_t'] == pytest.approx(0)
        assert event['time'] >= seat['time'] + seat['accel_t'] + seat['cruise_t'] + seat['decel_t']


def test_deceleration_in_rubber_is_gentle_for_all_heads():
    trace = run('gentle-rubber', scenario='all-pairs-trajectory')
    braked = set()
    for m in trace['moves']:
        if not m['phase'].startswith(('grab ', 'release ')) or m['direction'][0] <= 0 or m['decel_t'] <= 1e-9:
            continue
        tool = int(m['phase'].split('T')[-1])
        dock_x, _ = trace['model']['docks'][tool]
        if planned_endpoint(m)[0] > dock_x - trace['model']['contact_depth'] + 1e-5:
            assert m['accel'] <= trace['model']['contact_accel']
            braked.add(m['phase'])
    assert braked == {f'{phase} T{tool}' for phase in ('grab', 'release') for tool in range(4)}


@pytest.mark.parametrize('retract', [0, .2])
def test_lowering_only_the_dock_retract_lowers_the_prime_too(tmp_path, retract):
    overrides = tmp_path / 'retract.cfg'
    overrides.write_text(f'[ff_toolchange]\ndock_retract: {retract}\n')
    trace = run('less-retract', '--overrides', str(overrides), scenario='t0-t3-trajectory')
    filament = [c['end'][3] - c['start'][3] for c in trace['motion_commands']
                if c['start'][:3] == c['end'][:3] and c['start'][3] != c['end'][3]]
    # The pull in the dock and the prime over the print, and nothing else.
    assert set(round(e, 6) for e in filament) == ({-retract, retract} if retract else set())


def test_async_motor_completion_is_reported_without_extending_return_time():
    trace = run('motor-timing', scenario='all-pairs-trajectory')
    assert any(op['motor_tail_seconds'] > 0 for op in trace['operations'])
    for op in trace['operations']:
        scheduled = [m['time'] + m['duration'] for m in trace['motor_moves'] if m['time'] < op['end']]
        expected = max(scheduled, default=op['end'])
        assert op['motor_complete_at'] == pytest.approx(expected)
        assert op['return_complete_at'] == op['end']
        assert op['all_motion_complete_at'] == pytest.approx(max(op['end'], expected))
        assert op['all_motion_seconds'] == pytest.approx(op['duration'] + op['motor_tail_seconds'])
    # Repeated changes must not overwrite or overlap an unfinished motor move.
    for previous, following in zip(trace['motor_moves'], trace['motor_moves'][1:]):
        assert following['time'] >= previous['time'] + previous['duration'] - 1e-6


def test_normal_approach_then_single_low_acceleration_seat():
    trace = run('soft-ease', scenario='t0-t3-trajectory')
    model = trace['model']
    dock_x, _ = model['docks'][3]
    span_x = dock_x - model['contact_depth'] - model['contact_margin']
    assert model['ease_distance'] == dock_x - span_x == 5
    lane = [m for m in trace['moves'] if m['phase'] == 'grab T3'
            and m['start'][0] >= 250 - 1e-6 and abs(m['direction'][0]) == 1]
    # In at travel speed, one gentle move to the seat, one gentle move out of
    # the rubber with the head, and away at travel speed.
    approach, seat, carried, away = lane
    assert [planned_endpoint(m)[0] for m in lane] == pytest.approx([span_x, dock_x, span_x, 250])
    for travel in (approach, away):
        assert travel['accel'] == model['rail_accel']
        assert travel['cruise_v'] > 500
    assert seat['accel'] == carried['accel'] == model['contact_accel']
    assert seat['cruise_v'] == pytest.approx(model['contact_speed'])
    assert carried['cruise_v'] == pytest.approx(model['withdrawal_speed'])
    assert end_speed(seat) == pytest.approx(0, abs=1e-6)
    assert carried['start_v'] == 0
    # Neither end of the rubber is a stop.
    assert end_speed(approach) == pytest.approx(seat['start_v']) == pytest.approx(20)
    assert end_speed(carried) == pytest.approx(away['start_v']) == pytest.approx(20)


def test_faster_contact_brakes_earlier_instead_of_harder():
    trace = run('contact-40', '--contact-speed', '40', scenario='t0-t3-trajectory')
    model = trace['model']
    assert model['contact_speed'] == 40
    assert model['contact_accel'] == 50
    # Stopping from 40 mm/s at 50 mm/s^2 takes 16 mm, not the configured 5.
    assert model['configured_ease_distance'] == 5
    assert model['ease_distance'] == pytest.approx(16)
    assert_rubber_speed_limit(trace)
    for tool, phase in [(0, 'release T0'), (3, 'grab T3')]:
        dock_x, _ = model['docks'][tool]
        seat, = [m for m in trace['moves'] if m['phase'] == phase
                 and planned_endpoint(m)[0] == pytest.approx(dock_x)]
        assert seat['start'][0] == pytest.approx(dock_x - 16)
        assert seat['accel'] == 50
        assert seat['start_v'] == pytest.approx(40)
        assert end_speed(seat) == pytest.approx(0, abs=1e-6)
    assert trace['dock_warnings'] == []


def test_carried_exit_is_gentle_and_verified_empty_exit_is_fast():
    trace = run('exit-payload', scenario='t0-t3-trajectory')
    speed, accel = trace['model']['withdrawal_speed'], trace['model']['contact_accel']
    # Acceleration and speed must stay gentle until the nozzle clears both
    # rubber and margin.
    dock_x = trace['model']['docks'][3][0]
    exit_x = dock_x - trace['model']['contact_depth'] - trace['model']['contact_margin']
    carried = [m for m in trace['moves'] if m['phase'] == 'grab T3'
               and m['direction'][0] < 0 and m['start'][0] > 250]
    assert all(m['mounted'] == 3 for m in carried)
    for m in carried:
        if max(m['start'][0], planned_endpoint(m)[0]) > exit_x + 1e-5:
            assert m['accel'] <= accel
            assert max(m['start_v'], m['cruise_v']) <= speed + 1e-5
    free = [m for m in carried if m['accel'] > accel]
    assert free
    assert all(m['start'][0] <= exit_x + 1e-5 for m in free)
    boundary = next(m for m in carried if abs(planned_endpoint(m)[0] - exit_x) < 1e-5)
    end_v = boundary['cruise_v'] - boundary['accel'] * boundary['decel_t']
    assert end_v == pytest.approx(speed)
    assert free[0]['start_v'] == pytest.approx(end_v)
    empty = [m for m in trace['moves'] if m['phase'] == 'release T0' and m['direction'][0] < 0]
    assert len(empty) == 1
    assert empty[0]['mounted'] is None
    assert empty[0]['cruise_v'] > 200
    unlock = next(e for e in trace['events'] if e['phase'] == 'release T0'
                  and e['kind'] == 'lock' and e.get('action') == 'RELEASE')
    assert empty[0]['time'] >= unlock['time']
    assert planned_endpoint(empty[0])[0] == 250


def test_failed_unlock_never_uses_fast_empty_withdrawal():
    trace = run('held-on-error', '--fail-unlock', scenario='t0-t3-trajectory', success=False)
    retreats = [m for m in trace['moves'] if m['phase'] == 'release T0'
                and m['direction'][0] < 0 and m['start'][0] > 250]
    # Backs out of the rubber before each of the two further attempts.
    assert len(retreats) == 2
    assert all(m['mounted'] == 0 and m['cruise_v'] <= trace['model']['withdrawal_speed']
               and m['accel'] <= trace['model']['contact_accel'] for m in retreats)


def test_contact_speed_assertion_detects_a_fast_entry():
    trace = run('fast', '--contact-speed', '70', '--contact-accel', '150', scenario='t0-t3-trajectory')
    assert_rubber_speed_limit(trace)
    trace['model']['contact_speed'] = 20
    with pytest.raises(AssertionError):
        assert_rubber_speed_limit(trace)


@pytest.mark.parametrize('flags', [['--fail-grab', '3'], ['--fail-unlock']])
def test_contact_retries_remain_slow_and_restore_motion_limits(flags):
    trace = run('soft-error', *flags, scenario='t0-t3-trajectory', success=False)
    assert_rubber_speed_limit(trace)
    assert trace['final_motion_limits']['max_accel'] == 30000
    assert trace['final_motion_limits']['minimum_cruise_ratio'] == .5
    assert trace['checks'] == []


def test_invalid_contact_geometry_fails_before_moving(tmp_path):
    overrides = tmp_path / 'overrides.cfg'
    overrides.write_text('[ff_toolchange]\ncontact_depth: 45\n')
    trace = run('overlap', '--overrides', str(overrides), scenario='t0-t3-trajectory', success=False)
    assert any('overlaps the dock clearance corridor' in e for e in trace['summary']['errors'])
    assert not any(c['phase'].startswith(('grab ', 'release ')) for c in trace['motion_commands'])


def test_deeper_rubber_is_left_gently_all_the_way(tmp_path):
    overrides = tmp_path / 'overrides.cfg'
    overrides.write_text('[ff_toolchange]\ncontact_depth: 10\n')
    trace = run('deep-rubber', '--overrides', str(overrides), scenario='t0-t3-trajectory')
    assert_rubber_speed_limit(trace)
    carried, away = [m for m in trace['moves'] if m['phase'] == 'grab T3'
                     and m['direction'][0] < 0 and m['start'][0] > 250]
    assert planned_endpoint(carried)[0] == pytest.approx(297 - 10 - 2.5)
    assert carried['accel'] == trace['model']['contact_accel']
    assert away['accel'] == trace['model']['rail_accel']
    assert trace['checks'][-1]['passed']


def test_second_lock_starts_at_the_dock_and_finishes_on_the_way_out():
    trace = run('second-lock', scenario='all-pairs-trajectory')
    grabs = [e for e in trace['events'] if e['kind'] == 'lock' and e['action'] == 'GRAB2']
    assert len(grabs) == 13
    for event in grabs:
        dock = trace['model']['docks'][event['mounted']]
        lock = next(m for m in trace['motor_moves'] if m['distance'] == pytest.approx(.03)
                    and m['time'] >= event['time'] - 1e-6)
        out = next(m for m in trace['moves'] if m['time'] >= event['time'] - 1e-6
                   and m['direction'][0] < 0)
        assert out['start'][:2] == dock
        assert lock['time'] <= out['time'] < lock['time'] + lock['duration']


def test_contact_failure_restores_precise_cruise_ratio(tmp_path):
    overrides = tmp_path / 'overrides.cfg'
    ratio = .987654321123
    overrides.write_text(f'[printer]\nminimum_cruise_ratio: {ratio}\n')
    trace = run('ratio', '--overrides', str(overrides), '--fail-grab', '3',
                scenario='t0-t3-trajectory', success=False)
    assert trace['final_motion_limits']['minimum_cruise_ratio'] == ratio
    assert_rubber_speed_limit(trace)


def test_async_unlock_overlaps_braking_and_keeps_both_withdrawal_gates():
    sync = run('sync-unlock', '--async-unlock', '0', '--unlock-duration', '1', scenario='t0-t3-trajectory')
    overlap = run('async-unlock', '--async-unlock', '1', '--unlock-duration', '1', scenario='t0-t3-trajectory')
    assert sync['model']['unlock_duration_estimate'] == overlap['model']['unlock_duration_estimate'] == 1
    assert overlap['summary']['mean_swap_seconds'] < sync['summary']['mean_swap_seconds'] - .35
    start = next(e for e in overlap['events'] if e['kind'] == 'async_unlock_start')
    final = next(m for m in overlap['moves'] if m['phase'] == start['phase'] and m['direction'][0] > 0
                 and m['accel'] == overlap['model']['contact_accel'])
    finish = final['time'] + final['accel_t'] + final['cruise_t'] + final['decel_t']
    assert start['requested_time'] == pytest.approx(final['time'])
    assert final['start_v'] == pytest.approx(overlap['model']['contact_speed'], abs=1e-4)
    assert final['time'] <= start['time'] < finish
    assert start['pulse_end'] <= start['completion_estimate']
    seated = next(e for e in overlap['events'] if e['kind'] == 'sensor'
                  and e.get('sensor') == 'extruder_pos1' and e['value'])
    release = next(e for e in overlap['events'] if e['kind'] == 'lock' and e.get('action') == 'RELEASE')
    retreat = next(m for m in overlap['moves'] if m['phase'] == start['phase'] and m['direction'][0] < 0)
    assert retreat['time'] >= max(finish, seated['time'], release['time'], start['completion_estimate'])
    assert not any(e['kind'] == 'async_unlock_start' for e in sync['events'])
    for a, b in zip(overlap['motor_moves'], overlap['motor_moves'][1:]):
        assert b['time'] >= a['time'] + a['duration'] - 1e-6


def test_async_unlock_waits_for_a_second_lock_still_moving(tmp_path):
    overrides = tmp_path / 'slow-lock.cfg'
    overrides.write_text("""[gcode_macro FF_MOTOR_GRAB2]
gcode:
    MANUAL_STEPPER STEPPER=gear_stepper ENABLE=1 SET_POSITION=0 MOVE=0.03 SPEED=0.01 ACCEL=1.25 SYNC=0
""")
    trace = run('slow-lock', '--async-unlock', '1', '--unlock-duration', '1',
                '--overrides', str(overrides), scenario='t0-t3-trajectory')
    start = next(e for e in trace['events'] if e['kind'] == 'async_unlock_start')
    second = next(m for m in trace['motor_moves'] if m['phase'] == 'grab T0'
                  and m['distance'] == pytest.approx(.03))
    assert start['motor_serialization_delay'] > 0
    assert start['time'] == pytest.approx(second['time'] + second['duration'])


@pytest.mark.parametrize('flags', [['--fail-unlock'], ['--fail-seat', '0']])
def test_async_unlock_fault_never_permits_empty_withdrawal(flags):
    trace = run('async-fault', '--async-unlock', '1', '--unlock-duration', '1', *flags, scenario='t0-t3-trajectory', success=False)
    assert any(e['kind'] == 'async_unlock_failed' and e['latch_state'] == 'unknown'
               for e in trace['events'])
    assert not any(m['phase'] == 'release T0' and m['direction'][0] < 0 for m in trace['moves'])
    assert not any(e['kind'] == 'phase' and e['phase'] == 'grab T3' for e in trace['events'])
    assert not trace['operations'][-1]['passed']
    assert trace['final_motion_limits']['max_accel'] == 30000
    assert trace['final_motion_limits']['minimum_cruise_ratio'] == .5


def test_async_unlock_rejects_unsupported_start(tmp_path):
    overrides = tmp_path / 'unsupported.cfg'
    overrides.write_text('[creator5_sim]\ndock_support_depth: 4\n')
    trace = run('unsupported', '--async-unlock', '1', '--unlock-duration', '1', '--overrides', str(overrides), scenario='t0-t3-trajectory', success=False)
    assert any('outside supported rail' in error for error in trace['summary']['errors'])
    assert not any(e['kind'] == 'async_unlock_start' for e in trace['events'])
    assert not any(m['phase'] == 'release T0' and m['direction'][0] < 0 for m in trace['moves'])


def test_async_unlock_waits_for_delayed_endpoint_sensor():
    trace = run('delayed-seating', '--async-unlock', '1', '--unlock-duration', '1', '--sensor-delay', '.8', scenario='t0-t3-trajectory')
    start = next(e for e in trace['events'] if e['kind'] == 'async_unlock_start')
    seated = next(e for e in trace['events'] if e['kind'] == 'sensor'
                  and e.get('sensor') == 'extruder_pos1' and e['value'])
    release = next(e for e in trace['events'] if e['kind'] == 'lock' and e.get('action') == 'RELEASE')
    assert seated['time'] > start['completion_estimate']
    retreat = next(m for m in trace['moves'] if m['phase'] == 'release T0' and m['direction'][0] < 0)
    assert retreat['time'] >= max(seated['time'], release['time'])


def test_async_unlock_partial_scheduling_failure_finishes_docking_but_never_withdraws(tmp_path):
    overrides = tmp_path / 'partial-schedule.cfg'
    overrides.write_text('[creator5_sim]\nfail_async_schedule: True\n')
    trace = run('partial-schedule', '--async-unlock', '1', '--unlock-duration', '1', '--overrides', str(overrides), scenario='t0-t3-trajectory', success=False)
    assert any('scheduling failed' in error for error in trace['summary']['errors'])
    assert trace['summary']['latch_state'] == 'unknown'
    assert any(m['phase'] == 'release T0' and m['distance'] < 0 for m in trace['motor_moves'])
    seats = [m for m in trace['moves'] if m['phase'] == 'release T0' and m['direction'][0] > 0]
    assert planned_endpoint(seats[-1])[0] == pytest.approx(trace['model']['docks'][0][0])
    assert not any(m['phase'] == 'release T0' and m['direction'][0] < 0 for m in trace['moves'])
    assert any(e['kind'] == 'async_unlock_failed' for e in trace['events'])


# The simulator's SIM_GUARD holds every move after the pause to two rules: Y
# travel only at machine X <= x_safe, and no lowering of Z while travelling.
@pytest.mark.parametrize('scenario', [
    'resume-after-load', 'resume-from-chute', 'resume-outside',
    'resume-offset', 'resume-after-purge', 'resume-from-below'])
def test_resume_after_pause_reaches_the_print_clear_of_the_docks(scenario):
    trace = run('resume', scenario=scenario)
    assert trace['dock_warnings'] == []
    assert trace['summary']['errors'] == []
    assert [c['passed'] for c in trace['checks']] == [True]
    # The last XY travel is level, at or above the height the head ends at.
    moves = trace['motion_commands']
    travel = [c for c in moves
              if c['start'][:2] != pytest.approx(c['end'][:2])][-1]
    assert travel['start'][2] == pytest.approx(travel['end'][2])
    assert travel['end'][2] >= moves[-1]['end'][2] - 1e-6


@pytest.mark.parametrize('scenario', [
    'jog-after-load', 'jog-after-offset-load', 'jog-after-idle-load'])
def test_filament_operation_leaves_the_head_clear_for_a_straight_move(scenario):
    trace = run('jog', scenario=scenario)
    assert trace['dock_warnings'] == []
    assert trace['summary']['errors'] == []
    assert [c['passed'] for c in trace['checks']] == [True]


def test_cancel_from_the_chute_docks_the_head_without_crossing():
    trace = run('cancel', scenario='cancel-from-chute')
    assert trace['dock_warnings'] == []
    assert trace['summary']['errors'] == []
    assert trace['summary']['mounted'] is None


def moves_from(trace, point):
    """The planned moves from the first one that ends at `point`."""
    moves = trace['motion_commands']
    first = next(i for i, c in enumerate(moves)
                 if c['end'][:3] == pytest.approx(point))
    return moves[first:]


# PAUSE lifts the head 10 mm over the print and AFC its z_hop, 2 mm; nothing in
# the pause may undo it.
# A job stopped by M25 has no such lift and stays at its own height.
@pytest.mark.parametrize('scenario, held', [
    ('purge-in-pause', [192, 97, 42]),
    ('clean-in-pause', [192, 97, 42]),
    ('purge-in-sd-pause', [192, 97, 30])])
def test_purging_in_a_pause_never_lowers_the_head(scenario, held):
    trace = run('purge', scenario=scenario)
    assert trace['summary']['errors'] == []
    assert trace['dock_warnings'] == []
    moves = moves_from(trace, held)
    assert min(c['end'][2] for c in moves) == pytest.approx(held[2])
    # The purge itself ran at the chute, and left the head clear of the docks.
    assert any(c['end'][:2] == pytest.approx([275, 254]) for c in moves)
    assert moves[-1]['end'][0] <= 250 + 1e-6


@pytest.mark.parametrize('scenario', [
    'purge-in-pause-unhomed', 'load-in-pause-unhomed'])
def test_filament_macros_do_not_home_a_paused_print(scenario):
    trace = run('unhomed', scenario=scenario)
    assert trace['verified']
    assert any('not homed' in e for e in trace['summary']['errors'])
    # PAUSE's lift is the last move: no homing, no travel.
    assert trace['motion_commands'][-1]['end'][:3] == pytest.approx([192, 97, 42])


# The wipe spot, and clean_wipe_z in machine Z under idle()'s 3.2 mm tool gap.
WIPE_SPOT = [266.5, 13.8]
WIPE_Z = 1.0 + 3.2


def wipe_touches(moves):
    return [c for c in moves if c['end'][:2] == pytest.approx(WIPE_SPOT)
            and c['end'][2] == pytest.approx(WIPE_Z)]


def travel_heights(moves):
    """Machine Z at both ends of every move that changes X or Y."""
    return [z for c in moves if c['start'][:2] != pytest.approx(c['end'][:2])
            for z in (c['start'][2], c['end'][2])]


def test_idle_purge_without_wipe_never_lowers_the_head():
    trace = run('purge', scenario='purge-no-wipe-after-print')
    assert trace['summary']['errors'] == []
    assert trace['dock_warnings'] == []
    moves = moves_from(trace, [192, 97, 150])
    assert min(c['end'][2] for c in moves) >= 150 - 1e-6
    assert any(c['end'][:2] == pytest.approx([275, 254]) for c in moves)
    assert not any(c['end'][:2] == pytest.approx(WIPE_SPOT) for c in moves)


# The wipe goes down at the pad only, and lifts back to the height the head
# started at before it travels anywhere else, docking included.
@pytest.mark.parametrize('scenario, start', [
    ('wipe-after-print', 150), ('wipe-after-print-mounted', 153.2)])
def test_wipe_from_a_high_head_travels_no_lower_than_it_started(scenario, start):
    trace = run('wipe', scenario=scenario)
    assert trace['summary']['errors'] == []
    assert trace['dock_warnings'] == []
    moves = moves_from(trace, [192, 97, start])
    assert wipe_touches(moves)
    assert min(travel_heights(moves[1:])) == pytest.approx(start)
    low = [c for c in moves if c['end'][2] < start - 1e-6]
    assert all(c['end'][:2] == pytest.approx(WIPE_SPOT) for c in low)


@pytest.mark.parametrize('scenario', ['wipe-empty-bed', 'clean-before-print'])
def test_low_head_on_a_clear_bed_is_wiped(scenario):
    trace = run('wipe', scenario=scenario)
    assert trace['summary']['errors'] == []
    assert trace['dock_warnings'] == []
    moves = moves_from(trace, [192, 97, 10])
    assert wipe_touches(moves)
    # Z10 in the tool's frame after the wipe.
    assert max(travel_heights(moves[1:])) == pytest.approx(13.2)


# The filament is fed by a head on the carriage, also when homing has just
# docked the one that was there.
@pytest.mark.parametrize('scenario', [
    f'{name}-idle-unhomed{suffix}' for name in ('purge', 'load', 'unload')
    for suffix in ('', '-mounted')])
def test_filament_macros_home_an_idle_printer_and_hold_the_head(scenario):
    trace = run('unhomed', scenario=scenario)
    assert trace['summary']['errors'] == []
    assert trace['dock_warnings'] == []
    chute = [c for c in trace['motion_commands']
             if c['end'][:2] == pytest.approx([275, 254])]
    assert chute
    # The last lock action before reaching the chute left a head locked on.
    locks = [e['action'] for e in trace['events']
             if e['kind'] == 'lock' and e['action'] in ('GRAB', 'RELEASE')]
    mounted = scenario.endswith('-mounted')
    assert locks == (['GRAB', 'RELEASE', 'GRAB'] if mounted else ['GRAB', 'RELEASE'])
    assert trace['summary']['mounted'] == (0 if mounted else None)


def test_resume_with_the_motors_off_moves_nothing():
    trace = run('unhomed', scenario='resume-unhomed')
    assert trace['verified']
    assert any('Must home' in e for e in trace['summary']['errors'])
    # Nothing after the head was left at the chute.
    assert trace['motion_commands'][-1]['end'][:2] == pytest.approx([275, 254])
