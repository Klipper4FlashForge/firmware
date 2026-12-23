"""Filament temperatures follow what AFC records as loaded in each head.

HelixScreen's slot editor writes a head's material with SET_MATERIAL on its AFC
lane, and sends no temperature with it, so every macro that heats a head has to
get there from the lane. Real pinned Klipper, AFC and shipped macros, through
filament_bench.py; the hardware is modeled.
"""
import json
import os
import re
import subprocess

import pytest

from lib.paths import ROOT

pytestmark = pytest.mark.simulator
BENCH = ROOT / 'qa/simulator/filament_bench.py'
PYTHON = os.environ.get('CREATOR5_SIM_PYTHON',
                        str(ROOT / 'work/creator5-sim/venv/bin/python3.12'))
# Head 1 on the carriage, and left hot and mounted so its target can be read.
MOUNT = 'BENCH_MOUNT TOOL=1\n'
KEEP = ' TOOL=1 RELEASE=0 HEAT_OFF=0'


def bench(*boots, **spec):
    result = subprocess.run([PYTHON, str(BENCH)],
                            input=json.dumps(dict(boots=boots, **spec)),
                            capture_output=True, text=True, timeout=200)
    assert result.returncode == 0, result.stderr
    results = json.loads(result.stdout)
    for boot in results:
        assert not [m for m in boot['messages'] if m.startswith('!!')]
    return results


def heated(commands):
    """Head 1's heater target left behind by each (tag, command) in turn."""
    gcode = MOUNT + ''.join(f'{command}\nBENCH_SNAPSHOT TAG={tag}\n'
                            for tag, command in commands)
    boot, = bench(gcode)
    return {tag: boot['snapshots'][tag]['targets'][1] for tag, _ in commands}


def test_load_unload_and_purge_use_the_lane_material():
    purge = 'PURGE WIPE=0' + KEEP
    assert heated([
        ('load', 'SET_MATERIAL LANE=e1 MATERIAL=PETG\nLOAD_FILAMENT' + KEEP),
        ('unload', 'UNLOAD_FILAMENT' + KEEP),
        ('purge', purge),
        ('asked', purge + ' PURGE_TEMP=235'),
        # No spool is linked, so this is what the last one left behind.
        ('leftover', 'AFC_SET_SPOOL_TEMP LANE=e1 EXTRUDER_TEMP=245\n' + purge),
    ]) == dict(load=270, unload=270, purge=240, asked=235, leftover=240)


def test_variant_names_heat_like_their_base_material():
    def load(name):
        return f'SET_MATERIAL LANE=e1 MATERIAL={name}\nLOAD_FILAMENT BOOST=0' + KEEP
    # Names HelixScreen's slot editor offers that the table does not list, one
    # where the longer of two matches has to win, and one matching nothing.
    assert heated([
        ('petg_gf', load('PETG-GF')),
        ('rpetg', load('rPETG')),
        ('asa_cf', load('ASA-CF')),
        ('pc_abs', load('PC-ABS-GF')),
        ('ppa_cf', load('PPA-CF')),
        ('unknown', load('PEEK')),
        ('purge', 'SET_MATERIAL LANE=e1 MATERIAL=PETG-GF\nPURGE WIPE=0' + KEEP),
    ]) == dict(petg_gf=240, rpetg=240, asa_cf=250, pc_abs=260, ppa_cf=270,
               unknown=220, purge=240)


def test_a_lane_without_material_gets_the_default():
    assert heated([
        ('load', 'LOAD_FILAMENT' + KEEP),
        ('purge', 'PURGE WIPE=0' + KEEP),
    ]) == dict(load=250, purge=220)          # load adds its 30 C boost


@pytest.mark.parametrize('material,temp', [('PETG', 240), ('PETG-GF', 240)])
def test_print_start_clean_uses_the_lane_material(material, temp):
    boot, = bench(MOUNT + f'SET_MATERIAL LANE=e1 MATERIAL={material}\n'
                  '_FF_NOZZLE_CLEAN TOOLS=1 TEMP=220')
    cleaned = [m for m in boot['messages'] if 'nozzle clean' in m]
    assert [int(re.search(r'at (\d+) C', m)[1]) for m in cleaned] == [temp]


def test_material_survives_a_restart_and_filament_removal_clears_it():
    first, second = bench(
        'SET_MATERIAL LANE=e1 MATERIAL=PETG\nSET_COLOR LANE=e1 COLOR=FF0000\n'
        'SET_MATERIAL LANE=e2 MATERIAL=PETG',       # no colour, no spool
        'BENCH_SNAPSHOT TAG=restarted\n'
        'BENCH_FILAMENT TOOL=1 PRESENT=0\nBENCH_FILAMENT TOOL=1 PRESENT=1\n'
        'BENCH_SNAPSHOT TAG=reinserted',
        # What a screen without AFC left behind: AFC does not read it.
        database={'lane_data': {'T3': {'material': 'PETG'}}})
    assert first['lane_data']['T1']['material'] == 'PETG'
    assert first['lane_data']['T3']['material'] is None
    materials = lambda tag: [lane['material'] for lane in
                             second['snapshots'][tag]['lanes']]
    assert materials('restarted') == [None, 'PETG', 'PETG', None]
    assert materials('reinserted') == [None, '', 'PETG', None]
