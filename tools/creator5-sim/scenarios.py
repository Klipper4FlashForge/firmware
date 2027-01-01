"""One catalog for all selectable Creator 5 movement scenarios."""

SCENARIOS = {
    'swap': {
        "label": 'Warm tool swaps',
        "settings": {},
        "gcode": """; A warm, loaded four-head printer, with AFC owning the slicer's T commands.
PREP
SET_KINEMATIC_POSITION X=150 Y=150 Z=10
SIM_BEGIN
T0
SIM_CHECK TOOL=0
G1 X150 Y150 F30000
M400
T1
M400
SIM_CHECK TOOL=1 X=150 Y=150 Z=10
T2
M400
SIM_CHECK TOOL=2 X=150 Y=150 Z=10
T3
M400
SIM_CHECK TOOL=3 X=150 Y=150 Z=10
T0
M400
SIM_CHECK TOOL=0 X=150 Y=150 Z=10
SIM_REPORT
""",
    },
    'all-pairs': {
        "label": 'All 12 tool pairs',
        "settings": {},
        "gcode": """; An Euler circuit visits every directed pair of distinct physical heads.
PREP
SET_KINEMATIC_POSITION X=150 Y=150 Z=10
SIM_BEGIN
T0
M400
SIM_CHECK TOOL=0
G1 X150 Y150 F30000
M400
T1
M400
SIM_CHECK TOOL=1 X=150 Y=150 Z=10
T0
M400
SIM_CHECK TOOL=0 X=150 Y=150 Z=10
T2
M400
SIM_CHECK TOOL=2 X=150 Y=150 Z=10
T0
M400
SIM_CHECK TOOL=0 X=150 Y=150 Z=10
T3
M400
SIM_CHECK TOOL=3 X=150 Y=150 Z=10
T1
M400
SIM_CHECK TOOL=1 X=150 Y=150 Z=10
T2
M400
SIM_CHECK TOOL=2 X=150 Y=150 Z=10
T1
M400
SIM_CHECK TOOL=1 X=150 Y=150 Z=10
T3
M400
SIM_CHECK TOOL=3 X=150 Y=150 Z=10
T2
M400
SIM_CHECK TOOL=2 X=150 Y=150 Z=10
T3
M400
SIM_CHECK TOOL=3 X=150 Y=150 Z=10
T0
M400
SIM_CHECK TOOL=0 X=150 Y=150 Z=10
SIM_REPORT
""",
    },
    'pickup-e2': {
        "label": 'Empty carriage → T2',
        "settings": {},
        "gcode": """; Matches the AFC log's None -> e2 selection, with an empty carriage.
PREP
SET_KINEMATIC_POSITION X=150 Y=150 Z=10
SIM_BEGIN
T2
M400
SIM_CHECK TOOL=2 X=150 Y=150 Z=10
SIM_REPORT
""",
    },
    'mapping': {
        "label": 'AFC tool mapping',
        "settings": {},
        "gcode": """PREP
SET_KINEMATIC_POSITION X=150 Y=150 Z=10
SIM_BEGIN
SET_MAP LANE=e2 MAP=T0
T0
M400
SIM_CHECK TOOL=2
; Selecting the same mapped head should avoid a second mechanical swap.
T0
M400
SIM_CHECK TOOL=2
G1 X150 Y150 F30000
M400
T1
M400
SIM_CHECK TOOL=1 X=150 Y=150 Z=10
SIM_REPORT
""",
    },
    'heating': {
        "label": 'Cold-head heating',
        "settings": {'temperature': 25.0},
        "gcode": """PREP
SET_KINEMATIC_POSITION X=150 Y=150 Z=10
M104 T0 S220
M104 T1 S220
M104 T2 S220
M104 T3 S220
SIM_BEGIN
T0
M400
SIM_CHECK TOOL=0
G1 X150 Y150 F30000
M400
T1
M400
SIM_CHECK TOOL=1 X=150 Y=150 Z=10
SIM_REPORT
""",
    },
    'brush': {
        "label": 'Brush and resume',
        "settings": {},
        "gcode": """PREP
SET_KINEMATIC_POSITION X=150 Y=150 Z=10
T0
G90
G1 X280 Y150 Z10 F12000
M400
SIM_BEGIN
AFC_BRUSH
SIM_CHECK TOOL=0 X=280 Y=150 Z=10
; The brush now returns XYZ before restoring the saved modes.
G1 X150 Y150 Z10 F12000
M400
SIM_CHECK TOOL=0 X=150 Y=150 Z=10
; A subsequent swap must also return to the recovered print position.
T2
M400
SIM_CHECK TOOL=2 X=150 Y=150 Z=10
SIM_REPORT
""",
    },
}


def brush(x=280, relative=False, tool=0, z=10):
    continuation = 'G1 X1 Y2 Z1' if relative else 'G1 X150 Y150 Z10 F12000'
    destination = f'X={x + 1} Y=152 Z={z + 1}' if relative else 'X=150 Y=150 Z=10'
    return f"""PREP
SET_KINEMATIC_POSITION X=150 Y=150 Z=10
T{tool}
G90
G1 X{x} Y150 Z{z} F1234
M83
{'G91' if relative else 'G90'}
M400
SIM_BEGIN
AFC_BRUSH
SIM_CHECK TOOL={tool} X={x} Y=150 Z={z}
{continuation}
M400
SIM_CHECK TOOL={tool} {destination}
T2
M400
SIM_CHECK TOOL=2 {destination}
SIM_REPORT
"""

for x in (240, 245, 280):
    for relative in (False, True):
        name = f'brush-{x}-{relative}'
        SCENARIOS[name] = {'label': f'Brush from X{x} · {"relative" if relative else "absolute"}',
                           'gcode': brush(x, relative), 'settings': {}}
SCENARIOS['brush-offset'] = {'label': 'Brush with T3 offset',
                              'gcode': brush(tool=3), 'settings': {}}
SCENARIOS['missing-grab'] = dict(SCENARIOS['swap'], label='Failed T1 grab',
                                 settings={'fail_grab': 1}, expected_error='grab sensor never activated')
SCENARIOS['failed-unlock'] = dict(SCENARIOS['swap'], label='Failed unlock',
                                  settings={'fail_unlock': True}, expected_error='release failed')
SCENARIOS['brush-too-high'] = {
    'label': 'Brush exceeding Z limit', 'settings': {},
    'expected_error': 'Move out of range',
    'gcode': 'PREP\nSET_KINEMATIC_POSITION X=150 Y=150 Z=268\nSIM_BEGIN\nAFC_BRUSH\nSIM_REPORT\n',
}

for z in (1, 100):
    SCENARIOS[f'brush-z{z}'] = {'label': f'Brush and return to Z{z}',
                               'gcode': brush(z=z), 'settings': {}}

SCENARIOS['brush-below-zero'] = {'label': 'Brush starting below Z0',
                                'gcode': brush(z=-1), 'settings': {}}

def swap_t0_t3(x=150):
    return f"""PREP
SET_KINEMATIC_POSITION X=150 Y=150 Z=10
T0
G90
G1 X{x} Y150 Z10 F12000
M400
SIM_BEGIN
T3
M400
SIM_CHECK TOOL=3 X={x} Y=150 Z=10
SIM_REPORT
"""

SCENARIOS['t0-t3-trajectory'] = {
    'label': 'T0 → T3 · gentle seat and clear approach',
    'gcode': swap_t0_t3(), 'settings': {},
}
SCENARIOS['t0-t3-outside'] = {
    'label': 'T0 → T3 · outside start, guarded approach',
    'gcode': swap_t0_t3(x=280), 'settings': {},
}
SCENARIOS['all-pairs-trajectory'] = dict(
    SCENARIOS['all-pairs'], label='All 12 tool pairs · gentle seating',
    settings={})
SCENARIOS['dock-offset-boundary'] = {
    'label': 'Dock approach · tool offset puts X outside clearance',
    'gcode': swap_t0_t3(x=249.9).replace('T0\n', 'T3\n', 1)
              .replace('SIM_BEGIN\nT3\n', 'SIM_BEGIN\nT0\n')
              .replace('SIM_CHECK TOOL=3', 'SIM_CHECK TOOL=0'),
    'settings': {},
}

for x in (150, 280):
    gcode = brush(x=x)
    SCENARIOS[f'brush-{x}-baseline'] = {
        'label': f'Brush X{x} · original clear travel', 'settings': {},
        'gcode': gcode.replace('PREP\n', 'PREP\nSET_GCODE_VARIABLE MACRO=AFC_BRUSH VARIABLE=travel_speed VALUE=100\nSET_GCODE_VARIABLE MACRO=AFC_BRUSH VARIABLE=shortcuts VALUE=0\n', 1),
    }
    SCENARIOS[f'brush-{x}-optimized'] = {
        'label': f'Brush X{x} · optimized clear travel', 'settings': {}, 'gcode': gcode,
    }



def paused(tool=0, x=192, y=97, z=10, during='LOAD_FILAMENT', then='RESUME',
           guard=True):
    """Pause a print at XYZ, do something in the pause, then `then` under guard.

    SIM_GUARD makes every move after it obey the dock corridor and never lower
    Z while travelling in XY."""
    return f"""PREP
SET_KINEMATIC_POSITION X=150 Y=150 Z=10
T{tool}
G90
G1 X{x} Y{y} Z{z} F12000
M400
SIM_BEGIN
PAUSE
{during}
M400
SIM_GUARD ENABLE={int(guard)}
{then}
M400
SIM_REPORT
"""


def resumed(tool=0, x=192, y=97, z=10, during='LOAD_FILAMENT', guard=True):
    check = f'RESUME\nM400\nSIM_CHECK TOOL={tool} X={x} Y={y} Z={z}'
    return paused(tool, x, y, z, during, check, guard)


# Where a failed load or a jog leaves the head: in the chute, behind the docks.
AT_CHUTE = 'LOAD_FILAMENT\nG90\nG1 X275 F2400'
PAUSE_SCENES = {
    'resume-after-load': ('Resume after a load in pause', resumed()),
    'resume-from-chute': ('Resume with the head at the chute', resumed(during=AT_CHUTE)),
    'resume-outside': ('Resume to a point beyond x_safe', resumed(x=280, during=AT_CHUTE)),
    'resume-offset': ('Resume with T3 at machine X250.2',
                      resumed(tool=3, x=249.9, during=AT_CHUTE)),
    'resume-after-purge': ('Resume after a purge in pause',
                           resumed(z=30, during='PURGE')),
    'resume-from-below': ('Resume from the chute, below the print',
                          resumed(z=30, during=AT_CHUTE + '\nG1 Z10 F600')),
    'purge-in-pause': ('Purge in pause stays above the print',
                       paused(z=30, during='', then='PURGE\nM400\nSIM_CHECK TOOL=0 Z=42')),
    'clean-in-pause': ('Nozzle clean in pause stays above the print',
                       paused(z=30, during='',
                              then='_FF_NOZZLE_CLEAN TOOLS=0 TEMP=220\nM400\nSIM_CHECK TOOL=0 Z=42')),
    'jog-after-load': ('Straight jog after a load in pause',
                       paused(then='G1 X192 Y97 F6000\nM400\nSIM_CHECK TOOL=0 X=192 Y=97')),
    'jog-after-offset-load': ('Straight T3 jog after a load in pause',
                              paused(tool=3, then='G1 X192 Y97 F6000\nM400\nSIM_CHECK TOOL=3 X=192 Y=97')),
    'jog-after-idle-load': ('Straight jog after an idle load keeping the head',
                            """PREP
SET_KINEMATIC_POSITION X=150 Y=150 Z=10
LOAD_FILAMENT TOOL=0 RELEASE=0
M400
SIM_GUARD ENABLE=1
G1 X192 Y97 F6000
M400
SIM_CHECK TOOL=0 X=192 Y=97
SIM_REPORT
"""),
    'cancel-from-chute': ('Cancel with the head at the chute',
                          paused(during=AT_CHUTE,
                                 then='CANCEL_PRINT\nM400\nSIM_CHECK TOOL=-1')),
}
# A power cut in a print by T2, at a height that needs its frame, the print
# offset and a babystep to come out right. `then` still ran after the record.
# The dock guard covers RECOVER_PRINT. PURGE, after it, travels at X250 in the
# tool's frame, which for T2 is 0.2 mm past the guard's line in any print.
BACK = 'M400\nSIM_CHECK TOOL=2 X=192 Y=97 Z=30'
# The owner's touch, after RECOVER_PRINT ADJUST=1 stopped above the point.
TOUCH = 'RECOVER_PRINT_MOVE Z=-5\nRECOVER_PRINT_RESUME\n' + BACK


def cut(then='', above=0, end=TOUCH,
        recover='SIM_GUARD ENABLE=1\nRECOVER_PRINT ADJUST=1\nSIM_GUARD ENABLE=0'):
    then = f' THEN="{then}"' if then else ''
    return f"""PREP
SET_KINEMATIC_POSITION X=150 Y=150 Z=10
M104 T2 S220
T2
SIM_JOB_Z Z=0.08
SET_GCODE_OFFSET Z=0.05
G90
G1 X192 Y97 Z30 F12000
M400
SIM_BEGIN STATE=standby
SIM_CUT ABOVE={above}{then}
{recover}
{end}
SIM_REPORT
"""


for name, label, gcode in [
        ('recover', 'Recover a print after a power cut', cut()),
        ('recover-other-head', 'Recover from a cut just after a tool change',
         cut('SELECT_TOOL T=1')),
        ('recover-no-head', 'Recover from a cut in the middle of a tool change',
         cut('TOOLCHANGE_PARK')),
        ('recover-tall', 'Recover beside a finished object 25 mm taller',
         cut('TOOLCHANGE_PARK', above=25)),
        ('recover-discard', 'Give a recovery up over the part',
         cut(end='RECOVER_PRINT_MOVE Z=-5\nRECOVER_PRINT_DISCARD\nM400\n'
                 'SIM_CHECK TOOL=-1')),
        ('recover-auto', 'Recover on the saved height, with nothing to touch',
         cut('TOOLCHANGE_PARK', end=BACK, recover='RECOVER_PRINT')),
        ('recover-record', 'The height recorded through a tool change',
         """PREP
SET_KINEMATIC_POSITION X=150 Y=150 Z=10
M104 T2 S220
T0
G90
G1 X192 Y97 Z30 F12000
M400
SIM_BEGIN
SIM_TRACK
T2
M400
SIM_CHECK TOOL=2 X=192 Y=97 Z=30
SIM_REPORT
""")]:
    PAUSE_SCENES[name] = (label, gcode)
for name, (label, gcode) in PAUSE_SCENES.items():
    SCENARIOS[name] = {'label': label, 'gcode': gcode, 'settings': {},
                       'print_macros': True}
# A job stopped by M25: print_stats says paused and pause_resume does not.
SCENARIOS['purge-in-sd-pause'] = {
    'label': 'Purge while the SD job is stopped', 'settings': {}, 'print_macros': True,
    'gcode': """PREP
SET_KINEMATIC_POSITION X=150 Y=150 Z=10
T0
G90
G1 X192 Y97 Z30 F12000
M400
SIM_BEGIN STATE=paused
SIM_GUARD ENABLE=1
PURGE RELEASE=0 HEAT_OFF=0
M400
SIM_CHECK TOOL=0 Z=30
SIM_REPORT
""",
}
# Motors off in a pause: homing would drive Z into the print.
for name, command in [('purge', 'PURGE'), ('load', 'LOAD_FILAMENT')]:
    SCENARIOS[f'{name}-in-pause-unhomed'] = {
        'label': f'{command} in pause with the motors off', 'settings': {},
        'print_macros': True, 'expected_error': 'not homed',
        'gcode': paused(z=30, during='M84', then=command, guard=False),
    }
SCENARIOS['resume-unhomed'] = {
    'label': 'Resume with the motors off', 'settings': {}, 'print_macros': True,
    'gcode': resumed(during=AT_CHUTE + '\nM84', guard=False),
    'expected_error': 'Must home',
}

def idle(command, z=10, mounted=False, left=-1):
    """An idle, homed printer with the head left at Z, then `command` under guard.

    TOOL_Z_ADJUST gives T0 the 3.2 mm between tool Z and machine Z that a
    calibrated head has. With `mounted`, Z is in T0's frame."""
    return {'label': f'{command.splitlines()[-1]} from Z{z}', 'settings': {},
             'print_macros': True, 'gcode': f"""PREP
SET_KINEMATIC_POSITION X=150 Y=150 Z=10
TOOL_Z_ADJUST TOOL=0 VALUE=3.2
{'T0' if mounted else ''}
G90
G1 X192 Y97 Z{z} F12000
M400
SIM_BEGIN STATE=complete
SIM_GUARD ENABLE=1
{command}
M400
SIM_CHECK TOOL={left}
SIM_REPORT
"""}


SCENARIOS.update({
    'purge-no-wipe-after-print': idle('PURGE TOOL=0 WIPE=0', z=150),
    'wipe-after-print': idle('PURGE TOOL=0', z=150),
    'wipe-after-print-mounted': idle('PURGE RELEASE=0', z=150,
                                     mounted=True, left=0),
    'wipe-empty-bed': idle('PURGE TOOL=0'),
    'clean-before-print': idle('_FF_NOZZLE_CLEAN TOOLS=0 TEMP=220'),
})
# Motors off while idle: the macro homes, and G28 docks a mounted head.
for name, command in [('purge', 'PURGE'), ('load', 'LOAD_FILAMENT'),
                      ('unload', 'UNLOAD_FILAMENT')]:
    SCENARIOS[f'{name}-idle-unhomed'] = idle(f'M84\n{command} TOOL=0')
    SCENARIOS[f'{name}-idle-unhomed-mounted'] = idle(
        f'M84\n{command} RELEASE=0', mounted=True, left=0)

# Reference fixtures remain callable for regression comparisons, but the
# dropdown contains only current trajectories and useful safety cases.
CURRENT_REPLAYS = (
    'swap', 'all-pairs-trajectory', 't0-t3-trajectory', 't0-t3-outside',
    'brush', 'brush-offset', 'brush-z1', 'brush-z100', 'brush-below-zero',
    'dock-offset-boundary', 'mapping', 'heating', 'pickup-e2',
    'missing-grab', 'failed-unlock', 'brush-too-high',
)
for name, scene in SCENARIOS.items():
    scene['visible'] = name in CURRENT_REPLAYS
