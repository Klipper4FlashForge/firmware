"""The calibration behind calibrate_waves.py: finds the [wall_waves] model from accelerometer recordings. Needs numpy, gcc and the patched Klipper tree tools/creator5-sim/setup.py makes."""
import importlib.util, json, math, os, sys, types
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import numpy as np, wallfit as F
def _klipper():
    where = os.environ.get("KLIPPER") or os.path.join(HERE, "../../work/creator5-sim-noflash/klipper-path")
    if os.path.isfile(where): where = open(where).read()
    if not os.path.exists(where + "/klippy/extras/wall_waves.py"): sys.exit("no Klipper with the wave correction at %s -- see tools/vfa/README.md" % where)
    return os.path.abspath(where)
KLIPPER = _klipper()                             # the printer's own Klipper with vfa/noflash.patch applied, on this PC
def _extra():                                    # [wall_waves]' own code: what it plays on a move, from the same kin_wall.c
    if "wall_waves_19" not in sys.modules:
        def load(name, path, **kw): sp = importlib.util.spec_from_file_location(name, KLIPPER + path, **kw); m = importlib.util.module_from_spec(sp); sys.modules[name] = m; sp.loader.exec_module(m); return m
        src = load("chelper_19", "/klippy/chelper/__init__.py"); src.GCC_CMD = "gcc"; old = sys.modules.get("chelper"); sys.modules["chelper"] = src
        try: load("wall_waves_19", "/klippy/extras/wall_waves.py")
        finally: sys.modules.pop("chelper"); sys.modules.update({"chelper": old} if old else {})
    return sys.modules["wall_waves_19"]
PLACES = ((130, 130), (90, 85), (180, 170), (190, 95), (95, 170))
SPEEDS = (21.5, 23, 24.2, 25.8, 27.5, 31, 34, 37, 41, 44, 48, 53, 56, 64, 68, 80, 98, 117, 133, 152, 185, 205, 250, 280)
def length(v, look=1.1, most=205.): return min(most, max(26., v * v / 5000 + v * look + 2))
def survey(speeds=SPEEDS, angles=(0, 90, 45, 135)):          # one motor alone turns 1.4 times faster: above 350 mm/s it shakes by itself at 290 Hz, which would only disturb
    return [F.wall(w, a + 180 * ((i + j) % 2), PLACES[(i + 2 * j) % 5], length(w)) for i, v in enumerate(speeds) for j, a in enumerate(angles) for w in [v if a % 90 == 0 or v < 240 else 225 + 3 * (i % 2) * 5]]
ROUNDS = 3
def design(state, seconds, drift=None, log=None, n=32):
    """The walls that tell most about what is known worst, out of n speeds in four directions. No wall of a print is used: the walls to come may have any speed and direction"""
    q, (x, A, spans, local) = state; W = F.Waves(q, local); W.x, W.A, W.spans = x, A, spans; V = np.linalg.inv(A) + (sum(drift.get(k, 4.) * K for k, K in W.drift(x).items()) + np.diag(1e-12 * np.ones(len(x))) if drift is not None else 0.)
    D = (0, 90, 45, 135); c = [F.wall(v, a + 180 * ((i + j + k) % 2), PLACES[(i + 2 * j + 2 * k) % 5], length(v)) for i, v in enumerate(np.round(np.geomspace(20.4, 225, n), 1).tolist()) for j, a in enumerate(D) for k in (0, 1)]
    walls, _ = W.design(c, [F.wall(v, a, (130, y), length(v)) for v in np.geomspace(20, 300, 40) for a in D for y in (70, 130, 190)], seconds, V, log); return walls
def config(model=None, shift=None): return "[wall_waves]\n" + ("model: %s\n" % json.dumps(model) if model else "") + ("phase_shift: %.6f, %.6f\n" % tuple(shift) if shift else "")
def none(printer): return {n: [] for n in printer.fw}        # the shipped ripple tables stay off: the same waves are corrected here
def capture(printer, walls, model=None, shift=(0., 0.)):
    """shaking moves, then these walls, all in one drive -> everything the estimate needs from it"""
    P = F.probe_walls(); pause = .15; b, a = F.probe_commands(0, len(P)); r = printer.run(F.drive(P + walls, pause, before=b, after=a), config(model, shift)); m = r["motor"]
    return dict(pause=pause, walls=P + walls, probe=len(P), model=model, shift=shift, accel_t=r["accel_t"], accel=r["accel"][:, :2], motor={k: m[k] for k in ("t", "cA", "cB")})
def pieces(cap, q=None):
    """-> (pairs of shaking moves, wall passes, how much later this capture's accelerometer clock runs than that of the capture q came from)"""
    X = _extra(); n = cap["probe"]; none_ = dict.fromkeys(X.NAMES, ()); sh = cap["shift"]
    def play(i, way): return X.played(cap["model"] or none_, sh, X.probe_rows(F.PROBE_V, F.PROBE_AMP * (1 if i % 2 == 0 else -1)) if i < n else None, way)
    pairs = lambda c: F.differences(c[0:n:2], c[1:n:2]); c = F.cut(cap, cap["walls"], sh, play, cap.get("pause", .06)); dt = 0.
    if q is not None: dt = F.clock(pairs(c), q); c = F.cut(dict(cap, accel_t=cap["accel_t"] - dt), cap["walls"], sh, play, cap.get("pause", .06))
    h = F.hum(cap); [x.update(hum=h) for x in c]; return pairs(c), c[n:], dt
def first(cap, log=None):
    """what one drive over the survey tells: response, waves, and the model to play back"""
    p1, c1, _ = pieces(cap); q, qc = F.fit_response(p1, F.START, [F.WIDE] * 2, starts=(.88, 1., 1.12), log=log); W = F.Waves(q); [W.add([x]) for x in c1]; W.solve(4)
    q, qc = F.fit_response(p1, *W.rotor(F.START, [F.WIDE] * 2), starts=(W.near(F.START), W.near(q)), log=log); x = W.x; W = F.Waves(q); [W.add([x]) for x in c1]; W.x[:] = x; W.solve(3).find_spans(log=log).solve(3)
    if log: log("  round 1: %s, misfit %.2f %.2f" % (W.about(), *W.misfit()))
    return q, W, p1, c1
def again(q, W, pairs, walls, cap, log=None):
    """another drive, with the last model on. If the walls are those of an earlier drive, what the motors' change did sharpens the response; all drives together sharpen the waves"""
    p, c, dt = pieces(cap, q); same = [w["w"] for w in c] == [w["w"] for w in walls[-1]]; pairs = pairs + p + (F.differences(walls[-1], c) if same else []); walls = walls + [c]; q, qc = F.fit_response(pairs, *W.rotor(F.START, [F.WIDE] * 2), starts=(W.near(q),), log=log)
    x = W.x; W = F.Waves(q); by = {}; [by.setdefault(d["w"], []).append(d) for w in walls for d in w]; [W.add(v) for v in by.values()]; W.spans = True; W.x[:] = x; W.solve(2).settle(log).solve(3)
    if log: log("  round %d: %s, misfit %.2f %.2f, clock %.0f us" % (len(walls), W.about(), *W.misfit(), dt * 1e6))
    return q, qc, W, pairs, walls
def seconds(walls): return sum(math.hypot(w[5] - w[3], w[6] - w[4]) / w[0] + .9 for w in walls)
STEADY = {"motors' waves": .25, "friction": .25}      # what a power-on and some days change least (share of the usual, squared); the rest: twice as far as usual
def calibrate(printer, log=None, keep=None, rounds=ROUNDS, given=()):
    """Session 1: the same moves twice, the second time with the first result on; then walls picked where that leaves most doubt. Also picks the walls of the checks to come"""
    printer.fw = none(printer); S = survey(); keep = [] if keep is None else keep; keep.append(given[0] if given else capture(printer, S)); q, W, p1, c1 = first(keep[-1], log); r = (q, None, W, p1, [c1])
    for i in range(1, rounds): w = S if i == 1 else design((r[0], r[2].state()), 1.4 * seconds(S), log=log); keep.append(capture(printer, w, F.to_host(r[2], (0, 0)))); r = again(r[0], r[2], r[3], r[4], keep[-1], log)
    w = design((r[0], r[2].state()), CHECK, STEADY, log); return dict(q=r[0], qc=r[1], waves=r[2].state(), model=F.to_host(r[2], (0, 0)), angle=printer.home_angle(), check=[w[0::2], w[1::2]])
CHECK = 90.                                      # s of walls in the check after homing
def moved(state, printer):
    """How far (mm of belt) each motor's electrical angle is ahead of the calibration's at the same commanded position"""
    out = []
    for a, (now, then) in enumerate(zip(printer.home_angle(), state["angle"])): d = (now - then + math.pi) % (2 * math.pi) - math.pi; out.append((1, -1)[a] * d * F.ECYC / (2 * math.pi))
    return out
def check(state, printer, log=None, keep=None):
    """After homing: a short drive with the old model on, to follow what has drifted; then the walls once more with the result on"""
    m, sh, caps = state["model"], moved(state, printer), []
    for w in state["check"]: caps.append(capture(printer, w, m, sh)); m = follow(state, caps, log)
    if keep is not None: keep.extend(caps)
    return m, sh
def follow(state, caps, log=None):
    q = state["q"]; sig = [np.minimum(F.WIDE, np.hypot(F.DRIFT, np.sqrt(np.diag(s)))) for s in state["qc"]]; pairs, walls = [], []
    for cap in caps: p, c, dt = pieces(cap, q); pairs += p; walls += c; q, _ = F.fit_response(pairs, state["q"], sig, starts=(state["q"],), log=log)
    W = F.Waves(q, state["waves"][3]); [W.add([x]) for x in walls]; W.follow(state["waves"], log=log)
    if log: log("  check: %s, misfit %.2f %.2f, clock %.0f us, motors moved %.0f %.0f um" % (W.about(), *W.misfit(), dt * 1e6, *(1e3 * x for x in caps[0]["shift"])))
    return F.to_host(W, (0, 0))
def prepare(gcode, state, printer):
    """Session 2: the check, then the print with the result in printer.cfg. Nothing about the walls to come is used."""
    t = printer.seconds; m, sh = check(state, printer); print("  (check after homing: %.0f s of printer time)" % (printer.seconds - t), flush=True); f = os.environ.get("WALL_WAVES_SAVE")
    if f: json.dump(dict(model=m, shift=list(sh), calibration_s=round(t), check_s=round(printer.seconds - t)), open(f, "w"))
    return dict(fw=none(printer), extra_cfg=config(m, sh))
