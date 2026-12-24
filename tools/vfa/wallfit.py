"""Finds the waves a CoreXY printer puts into straight walls, from the toolhead accelerometer and the commanded motor positions, and writes the model that
klippy/extras/wall_waves.py plays back against them. Numpy only.
Every cause is expressed as the offset of the commanded position that would do the same: what the motors must do against it is then its negative.
 response   what an offset of the commands does to the accelerometer, per axis: rotor on its magnetic spring, carriage on its belt, nozzle on the carriage. Fitted from passes that
            differ only in the offsets, so nothing about belts or motors gets into it.
 catalogue  waves locked to the motors' own belts (motor detent; teeth on the motor pulleys, uneven once per turn) and to the X carriage (teeth on the X idlers): one size and
            phase each for the whole bed and all speeds, plus a part that turns with the direction of travel. Slow walls profit from what fast, cleaner passes show.
 local      what is left on one wall (uneven teeth, swinging spans), in a band around each line; only used if that same wall is driven again (rehearsal)."""
import math
import numpy as np
FS = 1600.; GRID = .0005; TAU = 2 * math.pi
PITCH, ECYC, REV = 2.02, .808, 40.4            # belt pitch, electrical cycle, pulley turn (mm of belt): printer.cfg, GT2 with 20 teeth
CURRENT, KTORQUE = 1.8, .1729                  # printer.base.cfg: run_current, motor_km (Nm/A); only the ratio of a belt's cam force to its length error, which the fitted tension takes up
RS, LS, POLES, LOOP = 1.7, .0026, 50, 1000.    # printer.base.cfg: motor_rs (ohm), motor_ls (H); pole pairs; Hz: bandwidth of the motor firmware's current loop (src/c5_mclib.c, c5_mclib_configure)
KSTIFF = 1e3 * KTORQUE * CURRENT * (TAU / ECYC) / (REV / TAU)  # N/mm: one motor's magnetic spring
def rad(w): return math.cos(math.radians(w[1])), math.sin(math.radians(w[1]))
def rates(w): c, s = rad(w); return w[0] * (c + s), w[0] * (c - s), w[0] * c
def middle(w): return (w[3] + w[5]) / 2, (w[4] + w[6]) / 2

# ---------------------------------------------------------------- moves
ACC, TRAVEL, STILL = 5000., 250., 1.5          # mm/s2, mm/s; s of standing still at the start: shows what fans do to the accelerometer
def drive(walls, pause=.15, before=(), after=()):
    l = ["SET_VELOCITY_LIMIT ACCEL=%d" % ACC, "G4 P%d" % (STILL * 1e3)]
    for i, (v, a, ip, x0, y0, x1, y1) in enumerate(walls):
        l += ["G0 X%.3f Y%.3f F15000" % (x0, y0), "G4 P%d" % (pause * 1e3)] + [c for j, c in before if j == i] + ["G0 X%.3f Y%.3f F%.3f" % (x1, y1, v * 60)] + [c for j, c in after if j == i]
    return "\n".join(l + ["G4 P100"]) + "\n"
BOX = (8., 240., 8., 248.)                      # mm. X stays on the bed side of [ff_toolchange] x_safe (250): past it the head on the carriage can hit the parked ones
def wall(v, a, c, L, ip=0, box=BOX):
    """a move of length L at angle a (degrees) through c, pushed inside the box"""
    ux, uy = math.cos(math.radians(a)), math.sin(math.radians(a)); hx, hy = abs(ux) * L / 2, abs(uy) * L / 2
    x, y = min(max(c[0], box[0] + hx), box[1] - hx), min(max(c[1], box[2] + hy), box[3] - hy); return (v, a, ip, round(x - ux * L / 2, 3), round(y - uy * L / 2, 3), round(x + ux * L / 2, 3), round(y + uy * L / 2, 3))
PROBE_V, PROBE_AMP = 90., 2.5
def probe_walls(v=PROBE_V, places=((130, 130), (75, 75), (185, 175)), lengths=(190., 140., 140.)): return [wall(v, a, c, L) for c, L in zip(places, lengths) for a in (0, 90) for _ in (0, 1)]
def probe_commands(n0, n, v=PROBE_V, amp=PROBE_AMP):
    """shake one way in the first pass of each pair, the other way in the second"""
    return [(n0 + i, "WALL_WAVES_PROBE SPEED=%g AMPLITUDE=%g" % (v, amp if i % 2 == 0 else -amp)) for i in range(n)], [(n0 + n - 1, "WALL_WAVES_PROBE AMPLITUDE=0")]

# ---------------------------------------------------------------- captures
def resample(t, a, g, m=12):
    """band-limited interpolation of evenly sampled a (rows) at the times g"""
    u = (g - t[0]) * (len(t) - 1) / (t[-1] - t[0]); i = np.floor(u).astype(int); k = np.arange(1 - m, m + 1); x = (u - i)[:, None] - k; h = np.sinc(x) * np.cos(np.pi * x / (2 * m + 1)) ** 2; return (a[:, np.clip(i[:, None] + k, 0, len(t) - 1)] * (h / h.sum(1, keepdims=True))).sum(2)
BACK = 1.                                      # s before a wall's even part from which its path is followed: a slack belt swings on for a while
def ramp(t, L, v):
    """way and speed t s into a move of length L from rest to rest"""
    v = min(v, math.sqrt(L * ACC)); a = v / ACC; T = L / v + a; t = np.clip(t, 0., T); up, down = t < a, t > T - a; s = np.where(up, ACC * t * t / 2, np.where(down, L - ACC * (T - t) ** 2 / 2, v * (t - a / 2))); return s, np.where(up, ACC * t, np.where(down, ACC * (T - t), v))
def way(t, w, last, pause):
    """x, y, vx, vy at times t from the start of wall w on, before it the way there from the end of the last one"""
    (v, a, ip, x0, y0, x1, y1), (xl, yl) = w[:7], last or w[3:5]; L = math.hypot(x1 - x0, y1 - y0); D = max(math.hypot(x0 - xl, y0 - yl), 1e-3); u = min(TRAVEL, math.sqrt(D * ACC)); s, sv = ramp(t, L, v); d, dv = ramp(t + pause + D / u + u / ACC, D, TRAVEL)
    ux, uy, dx, dy = (x1 - x0) / L, (y1 - y0) / L, (x0 - xl) / D, (y0 - yl) / D; return np.stack([xl + dx * d + ux * s, yl + dy * d + uy * s, dx * dv + ux * sv, dy * dv + uy * sv], 1)
def hum(run, floor=5.):
    """lines the accelerometer shows while nothing moves (Hz): fans"""
    m = run["motor"]; go = m["t"][np.argmax(np.abs(m["cA"] - m["cA"][0]) + np.abs(m["cB"] - m["cB"][0]) > .1)]; u = (run["accel_t"] > m["t"][0] + .05) & (run["accel_t"] < min(go, m["t"][0] + STILL) - .05); n = int(u.sum())
    if n < 800: return ()
    f = np.arange(8, 400, .2); t = np.arange(n) / FS; w = np.hanning(n); Z = np.abs(np.exp(-1j * TAU * np.outer(f, t)) @ ((run["accel"][u, :2] - run["accel"][u, :2].mean(0)) * w[:, None])).max(1) * 2 / w.sum(); out = []; low = max(floor * np.median(Z), 1.)
    while Z.max() > low and len(out) < 8: j = int(np.argmax(Z)); out.append(float(f[j])); Z[np.abs(f - f[j]) < 4 * FS / n] = 0
    return tuple(sorted(out))
def cut(run, walls, shift=(0., 0.), play=None, pause=.15):
    """the constant-speed part of each wall on a grid of its own -> [dict(w, z: acceleration 2 x n, o: offsets of the commands along X, Y (um), pos0: belts A, B and X at its start,
    way: x, y from BACK s before it on)]. play(i, way): the offsets of both motors (mm) that [wall_waves] played, every GRID seconds"""
    m = run["motor"]; t = m["t"]; A, C = m["cA"], m["cB"]; x, y = (A + C) / 2, (A - C) / 2; dt = t[1] - t[0]; i0 = 0; out = []; last = None
    for i, w in enumerate(walls):
        v, a, ip, x0, y0, x1, y1 = w[:7]; L = math.hypot(x1 - x0, y1 - y0); ux, uy = (x1 - x0) / L, (y1 - y0) / L; n = min(len(t), i0 + int((4 * L / v + 6) / dt))
        s = (x[i0:n] - x0) * ux + (y[i0:n] - y0) * uy; e = np.abs(-(x[i0:n] - x0) * uy + (y[i0:n] - y0) * ux); f = np.zeros(len(s), bool); q = int(.004 / dt) + 1; f[q:] = s[q:] - s[:-q] > .3 * v * q * dt
        k = np.nonzero((e < .08) & f & (s > L / 2))[0][0]; h = (L / 2 - v * v / (2 * ACC)) / v - .004; j = int(h / dt); u = slice(max(0, i0 + k - j), i0 + k + j); tm = np.mean(t[u] - (s[u.start - i0:u.stop - i0] - L / 2) / v)
        N = int(2 * h * FS); g = tm - h + np.arange(N) / FS; first = v / ACC + .004; walk = way(first - BACK + np.arange(int((2 * h + BACK) * FS) + 1) / FS, w, last, pause); p0 = walk[int(BACK * FS), :2]; p0 = (p0[0] + p0[1], p0[0] - p0[1], p0[0])
        z = resample(run["accel_t"], run["accel"][:, :2].T, g); o = np.zeros((2, N))
        if play:
            m = int((2 * h + BACK) / GRID) + 9; q = np.array(play(i, way(first - BACK + np.arange(m) * GRID, w, last, pause))) * 1e3; at = BACK + np.arange(N) / FS; q = resample(np.arange(m) * GRID, q, at); o = np.array([q[0] + q[1], q[0] - q[1]]) / 2
        out.append(dict(w=w, n=N, z=z, o=o, way=walk[:int(BACK * FS) + N, :2], pos0=(p0[0] + shift[0], p0[1] + shift[1], p0[2] + (shift[0] + shift[1]) / 2))); i0 += k + int((L / 2 / v + v / 2 / ACC + .012) / dt); last = (x1, y1)
    return out

# ---------------------------------------------------------------- response of one axis: offset of the command (um) -> acceleration (mm/s2) as the accelerometer reads it
ORDER = 4
NAMES = "w1 z1 w2 z2 mu w3 z3 mt tau kx ky kf cf".split(); NP = len(NAMES)
# rotor Hz, damping; carriage Hz, damping, mass ratio; nozzle Hz, damping, mass ratio; delay s; change of the belt's spring over X and Y; grip of the rail that stands still
SC = np.array([60, .05, 8, .02, .8, 30, .03, .05, 2e-4, .1, .1, 60 ** 2 * 39., 20.])
LO = np.array([120, .0, 45, .005, .3, 90, .01, .02, -4e-4, -.3, -.3, 0, 0]); HI = np.array([400, .4, 110, .12, 6, 220, .2, .4, 2e-3, .3, .3, 1e6, 400])
# What is known before the first calibration: the class of printer, not this one. Rotor on its magnetic spring: 170-270 Hz covers 40-48 mm NEMA17 motors at usual currents; carriage: near the
# printer's own shaper setting; the rest are orders of magnitude. The response alone hardly tells the rotor from the carriage's mass: the waves do (Waves.rotor).
START = [np.array([220., .03, 68., .04, 2., 140., .05, .1, 1e-4, 0., 0., 2.e5, 60.])] * 2
WIDE = np.array([50, .03, 12., .03, 1.5, 35, .04, .06, 3e-4, .1, .1, 1.5e5, 50])
DRIFT = np.array([5., .01, 2., .008, .2, 2., .01, .015, 1e-4, .03, .03, 3e4, 15.])                  # how far it may move until the next power-on: a few percent of each
SENSOR = 400.                                  # Hz: the accelerometer's low-pass as Klipper sets it up (LIS2DW12 at 1600 Hz: a quarter of the rate, second order)
EMF = KTORQUE / (CURRENT * POLES * LS)
def current(f):
    """The current loop works in the turning frame of the command and forgets an error with the winding's own R/L. When the command or the rotor shakes, the current in the winding lags behind
    for a moment: share of a command's shake that is lost, and (times EMF) what the rotor's own voltage adds to its magnetic spring"""
    s = 1j * TAU * np.asarray(f, float); return s * s / ((s + RS / LS) * (s + TAU * LOOP))
def parts(p, f, X=130., Y=130., still=False):
    w1, z1, w2, z2, mu, w3, z3, mt, tau, kx, ky, kf, cf = p; s = 1j * TAU * np.asarray(f, float); W1, W2, W3 = TAU * w1, TAU * w2, TAU * w3; k = W2 * W2 * (1 + kx * (X - 130) / 130 + ky * (Y - 130) / 130)
    N = (2 * z3 * W3 * s + W3 ** 2) / (s * s + 2 * z3 * W3 * s + W3 ** 2); b = 2 * z2 * W2 * s + k; m = s * s * (1 + mt * N) + (kf + cf * s if still else 0); T = b / (m + b); e = current(f); Q = W1 ** 2 * (1 - e) / (s * s + 2 * z1 * W1 * s + W1 ** 2 * (1 + EMF * e) + mu * m * T)
    return Q * T, N, np.exp(-s * tau)
def turn(p, w, f, k):
    """how far the rotor follows a shake of its command, per axis"""
    a = w[1] % 180; w1, z1, w2, z2, mu, w3, z3, mt, tau, kx, ky, kf, cf = p; still = (k == 0 and a == 90) or (k == 1 and a == 0); s = 1j * TAU * np.asarray(f, float); W1, W2, W3 = TAU * w1, TAU * w2, TAU * w3; X, Y = middle(w); b = 2 * z2 * W2 * s + W2 * W2 * (1 + kx * (X - 130) / 130 + ky * (Y - 130) / 130)
    N = (2 * z3 * W3 * s + W3 ** 2) / (s * s + 2 * z3 * W3 * s + W3 ** 2); m = s * s * (1 + mt * N) + (kf + cf * s if still else 0); e = current(f); return W1 ** 2 * (1 - e) / (s * s + 2 * z1 * W1 * s + W1 ** 2 * (1 + EMF * e) + mu * m * b / (m + b))
def gain(p, w, f, k):
    a = w[1] % 180; still = (k == 0 and a == 90) or (k == 1 and a == 0); H, N, D = parts(p, f, *middle(w), still); u = 1j * np.asarray(f) / SENSOR; return -(TAU * np.asarray(f)) ** 2 * 1e-3 * H * D / (1 + math.sqrt(2) * u + u * u)
def filt(p, w, k, N): f = np.fft.rfftfreq(N, 1 / FS); f[0] = 1e-3; return gain(p, w, f, k)
FRICTION = (.5, .25)                           # um rms: random friction seen as an offset of the command (measured: two passes of the same walls)
def noise_level(p, w, k, sens=1.):
    f = np.fft.rfftfreq(256, 1 / FS); f[0] = 1.; tau = .5 / w[0]; G = gain(p, w, f, k); Sf = np.sqrt(4 * tau / (1 + (TAU * f * tau) ** 2)) * FRICTION[k]; return f, np.sqrt((sens ** 2 + (np.abs(G) * Sf) ** 2) * FS / 2)
M_ = 64
HALF = np.sinc(np.arange(-20, 21) / 2) * np.cos(np.pi * np.arange(-20, 21) / 42) ** 2; HALF *= math.sqrt(2) / HALF.sum()       # after whitening every other sample is enough: nothing is left above 400 Hz
def whitener(p, w, k):
    f, sn = noise_level(p, w, k); sn = sn / np.clip((345 - f) / 30, 1e-4, 1); return np.fft.fftshift(np.fft.irfft(1 / sn, 256))[128 - M_:128 + M_ + 1] * np.hanning(2 * M_ + 3)[1:-1]
def white(h, x): return np.convolve(x, h, "same")

def differences(a, b):
    """what changed between two passes of the same walls, less the fans, as fit_response() takes it"""
    out = []
    for x, y in zip(a, b):
        n = min(x["n"], y["n"]); z = x["z"][:, :n] - y["z"][:, :n]; h = x.get("hum", ())
        if len(h): p = TAU * np.outer(np.arange(n) / FS, h); M = np.concatenate([np.cos(p), np.sin(p)], 1); z = z - (M @ np.linalg.lstsq(M, z.T, rcond=None)[0]).T
        out.append((x["w"], x["o"][:, :n] - y["o"][:, :n], z))
    return out
ALIKE = np.array([2., .008])                   # the rotor's resonance and damping are the motors', so both axes see nearly the same
def fit_response(pairs, prior, sig, starts=(1.,), rounds=30, lead=.03, log=None):
    """pairs: [(wall, difference of the offsets 2 x n, difference of the accelerations 2 x n)] -> parameters and their covariance per axis (Levenberg-Marquardt around the prior).
    starts: where to begin: parameters of both axes, or factors on the prior's carriage resonance"""
    rows = [(k, w, o.shape[1], np.fft.rfft(o[k], 2 * o.shape[1]), z[k], slice(int(lead * FS), o.shape[1] - 32), whitener(prior[k], w, k) / math.sqrt(2)) for w, o, z in pairs for k in (0, 1) if np.abs(o[k]).max() > .02]
    p0, sg = np.concatenate(prior), np.concatenate(sig); lo, hi = np.tile(LO, 2), np.tile(HI, 2); P0 = np.diag(1 / sg ** 2); best = None
    for i, v in enumerate(ALIKE): P0[np.ix_([i, NP + i], [i, NP + i])] += np.array([[1, -1], [-1, 1]]) / v ** 2
    pm = P0 @ p0 - sum((np.eye(2 * NP)[i] - np.eye(2 * NP)[NP + i]) * (p0[i] - p0[NP + i]) / v ** 2 for i, v in enumerate(ALIKE)); model = lambda p, k, w, n, O: np.fft.irfft(O * filt(p[k * NP:(k + 1) * NP], w, k, 2 * n), 2 * n)[:n]
    def resid(p):
        r = []
        for k, w, n, O, z, sl, h in rows: e = white(h, z - model(p, k, w, n, O))[sl]; r.append(e - e.mean())
        return r
    cost = lambda p, e, wt: sum(a * (x @ x) for a, x in zip(wt, e)) + p @ P0 @ p - 2 * p @ pm
    for st in starts:
        p = np.concatenate(st) if np.ndim(st) else p0.copy(); p[[2, NP + 2]] *= 1. if np.ndim(st) else st; p = np.clip(p, lo, hi); wt = np.ones(len(rows)); lam = 1e-2; e = resid(p); c = cost(p, e, wt)
        for r in range(rounds):
            A = P0.copy(); b = pm - P0 @ p
            for (k, w, n, O, z, sl, h), x, a in zip(rows, e, wt):
                m0 = model(p, k, w, n, O); R = np.empty((sl.stop - sl.start, NP)); ix = slice(k * NP, (k + 1) * NP)
                for i in range(NP): u = p.copy(); u[k * NP + i] += SC[i] * 1e-3; R[:, i] = white(h, (model(u, k, w, n, O) - m0) / (SC[i] * 1e-3))[sl]
                A[ix, ix] += a * R.T @ R; b[ix] += a * R.T @ x
            for _ in range(7):
                fr = np.ones(2 * NP, bool)
                for _ in range(3):             # those pushed against a limit stay there
                    dx = np.zeros(2 * NP); B = A + lam * np.diag(np.diag(A)); dx[fr] = np.linalg.solve(B[np.ix_(fr, fr)], b[fr]); out = fr & ((p + dx < lo) | (p + dx > hi)) & ((p <= lo) | (p >= hi))
                    if not out.any(): break
                    fr &= ~out
                u = np.clip(p + dx, lo, hi); e2 = resid(u); c2 = cost(u, e2, wt)
                if c2 < c: break
                lam *= 8
            else: break
            gainc = c - c2; p, e, lam = u, e2, max(lam / 6, 1e-7); wt = np.array([1 / max(1., np.mean(y * y)) for y in e]); c = cost(p, e, wt)
            if gainc < .5 and r > 2: break
        if best is None or c < best[0]: best = (c, p, A, r, e)
    c, p, A, r, e = best; V = np.linalg.inv(A); out, cov = [p[:NP], p[NP:]], [V[:NP, :NP], V[NP:, NP:]]
    if log:
        for k in (0, 1): log("  response %s misfit %.2f, %d rounds: " % ("xy"[k], math.sqrt(np.median([np.mean(y * y) for q, y in zip(rows, e) if q[0] == k])), r + 1) + " ".join("%s %.4g(%.2g)" % (NAMES[i], out[k][i], math.sqrt(cov[k][i, i])) for i in range(NP)))
    return out, cov

# ---------------------------------------------------------------- catalogue of waves
class Cat: pass
def catalogue(groove=16):
    c = []                                     # (source: 0 1 belt A B, 2 X; cycles per mm; kind; belt; expected size um; 1: changes sign with the direction)
    for a in (0, 1):
        c += [(a, h / ECYC + m / REV, "c", a, s * (1. if m == 0 else .15), 0) for h, s in ((1, 1.), (2, 2.), (3, .5), (4, 2.), (5, .3), (6, .5), (7, .3), (8, .3)) for m in (-1, 0, 1)]
        c += [(a, h / ECYC, "v", a, s, 0) for h, s in ((1, .1), (2, .1), (4, .2), (8, .1))]
        for k, s in ((1, 1.5), (2, .5), (3, .25), (4, .1)):
            for m in (-1, 0, 1): c += [(a, k / PITCH + m / REV, "e", a, s * (1. if m == 0 else .15), 0), (a, k / PITCH + m / REV, "e", a, s * (.2 if m == 0 else .03), 1)]
            c += [(2, k / PITCH, "i", a, s, 0), (2, k / PITCH, "i", a, .15 * s, 1)]
        c += [(a, k / REV, "e", a, .12, 0) for k in range(2, groove + 1)]
    o = Cat(); o.src, o.kap, o.kind, o.belt, o.size, o.dd = (np.array(x) for x in zip(*c)); return o
def rotor(rot, f): u = f / rot[0]; return 1 - u * u + 2j * rot[1] * u + EMF * current(f)
def transfer(q, rot, xy, f, k, kind, kap):
    """a belt's length error (um) or motor force -> offset of the command that moves axis k the same; f signed. Two parts: without the belt's tension, and per N of it (the belt pulls along the slope of its teeth)"""
    if kind in "cv": s = 1j * TAU * f; return (np.ones(len(f), complex) if kind == "c" else s / (s + RS / LS)), np.zeros(len(f), complex)      # torque; voltage (dead time, resistance): the current loop lets it through only when fast
    p = q[k]; R = rotor(rot, f); cam = 1j * TAU * kap / KSTIFF
    if kind == "e": return R, -cam * np.ones(len(f))
    if k == 1: return R.astype(complex), np.zeros(len(f), complex)
    W2 = TAU * p[2]; b = 2 * p[3] * W2 * 1j * TAU * f + W2 * W2 * (1 + p[9] * (xy[0] - 130) / 130 + p[10] * (xy[1] - 130) / 130); return R, -cam * (R * (TAU * p[0]) ** 2 / (b * p[4]) + 1)
# how far (mm) the motors trail the commanded position through friction along X and Y, and with the direction they turn (the driver turns towards the next microstep: half a step ahead);
# time (s) they trail by; how much more of the last two motor A has, and less motor B (their bearings and belts differ); belt tension (N) as teeth on the motor pulleys show it, and as those on the idlers do; the rotor's resonance (Hz) and damping. The response alone can't tell that one:
# its poles stay the same if the rotor's resonance falls while the carriage's rises. The waves can: at the rotor's resonance a belt error stops moving the head.
# loop: how much more of a command's shake is lost in the current loop than current() says (share of that)
MECH = "load_x load_y load_dir load_t load_dir_ab load_t_ab tension pull rotor_hz rotor_z loop".split(); NM = 11; TE, PU, RO = 6, 7, 8; MECH0 = np.array([.004, .004, -REV / 6400, 0., 0., 0., 10., 10., 220., .03, 0.]); MECHS = np.array([.004, .004, .002, 2e-4, .002, 5e-5, 6., 8., 50., .03, .3])    # start and what is known before
SPAN0 = np.array([80., 100., .03]); SPANS = np.array([20., 30., .02]); PRE = int(BACK * FS)          # free belt span: resonance at 200 mm (Hz), length at Y0 (mm), damping
def swing(kap, pos, y, sp):
    """swing of free belt spans per unit of tooth wave along paths, which begin at rest: pos (times x walls x motors) of belt, y (times x walls x 1)"""
    hz, l0, z = sp; dt = 1 / FS; w0 = TAU * hz * 200. / np.maximum(l0 + y, 10.); w = TAU * kap * np.gradient(pos, dt, axis=0); f = w0 ** 2 / (w0 ** 2 - w ** 2 + 2j * z * w0 * w) * np.exp(1j * TAU * kap * pos); fv = 1j * w * f; turn = np.exp(-1j * w * dt)
    zw = z * w0; wd = w0 * math.sqrt(1 - z * z); e = np.exp(-zw * dt); cd, sd = e * np.cos(wd * dt), e * np.sin(wd * dt); ft, vt = f * turn, fv * turn; u, v = f[0], fv[0]; out = np.empty(f.shape, complex); out[0] = u; a11, a12, a21, a22 = cd + sd * zw / wd, sd / wd, -sd * wd - zw * sd * zw / wd, cd - zw * sd / wd
    for i in range(1, len(f)): h, g = u - ft[i], v - vt[i]; u = f[i] + a11[i] * h + a12[i] * g; v = fv[i] + a21[i] * h + a22[i] * g; out[i] = u
    return out

OFF, OFFS, FAINT = .03, .15, .2           # OFFS: of the axis that stands still. Its friction gives way the more, the more it is shaken
class Waves:
    """Least squares for all walls at once: the catalogue, how far the motors trail, belt tension and the swing of the free belt spans, all printer-wide; and what is left per wall.
    Known before: how large each may be (first time), or the last calibration and how much may have drifted (then). x: Re, Im of the waves; MECH; Re, Im of the spans' waves (motor A: swing,
    its square; motor B: the same); the spans' three numbers."""
    def __init__(s, q, local=(.05, .05, 1.), lead=.1, prior=None):
        s.q, s.local, s.lead, s.cat = q, local, lead, catalogue(); s.m = m = len(s.cat.kap); s.D = []; s.iM, s.iC, s.iS = 2 * m, 2 * m + NM, 2 * m + NM + 8; s.spans = False
        s.x0, s.P0 = (np.concatenate([np.zeros(2 * m), MECH0, np.zeros(8), SPAN0]), np.diag(np.concatenate([1 / s.cat.size ** 2] * 2 + [1 / MECHS ** 2, np.ones(8), 1 / SPANS ** 2]))) if prior is None else prior[:2]
        s.x = s.x0.copy(); s.spans = bool(prior and prior[2]); s.steps = 0
    def add(s, passes):
        """the passes of one wall (as cut() returns them); their offsets may differ"""
        d = passes[0]; w, n = d["w"], min(p["n"] for p in passes); sl = slice(int(s.lead * FS), n - M_ // 2); J = np.empty((len(passes), 2))
        for k in (0, 1):                       # the model is off by some percent of what it describes: a pass with small waves (the first model on) tells more than one with large ones
            h = whitener(s.q[k], w, k)
            for i, p in enumerate(passes): J[i, k] = 1 / (1 + (OFFS if w[1] % 180 == (0, 90)[k == 0] else OFF) ** 2 * np.mean((white(h, p["z"][k][:n] - np.fft.irfft(np.fft.rfft(p["o"][k][:n], 2 * n) * filt(s.q[k], w, k, 2 * n), 2 * n)[:n])[sl]) ** 2))
        mix = lambda key: sum(p[key][:, :n] * g[:, None] for p, g in zip(passes, J / J.sum(0))); r = np.array(rates(w)); c = s.cat; f = r[c.src] * c.kap; js = np.nonzero((np.abs(r[c.src]) > 1.) & (np.abs(f) > 8) & (np.abs(f) < 322))[0]
        fl = np.arange(1, int(322 * n * 1.15 / FS)) / (n * 1.15) * FS; fl = fl[fl > 8]; none = lines(fl, w, (0., 0.), 0., 0.); may = np.stack([lines(fl, w, *a) - none for a in (((0., 0.), 1., 0.), ((0., 0.), 0., 1.), ((.05, 0.), 0., 0.))])
        C, S = rad(w); sx, sy = (float(np.sign(round(x, 6))) for x in (C, S)); g = np.sign(np.round(r, 6)); lag = np.array([[sx, sy, g[0], r[0], g[0], r[0]] + [0] * 5, [sx, -sy, g[1], r[1], -g[1], -r[1]] + [0] * 5, [0] * NM])
        s.D.append(dict(w=w, n=n, J=J.sum(0), z=mix("z"), o=mix("o"), both=[sum(p["o"][:, :n] * g[k] for p, g in zip(passes, J / J.sum(0))) for k in (0, 1)], way=d["way"][:PRE + n], js=js, fs=f[js], may=(fl, may), wt=[1., 1.], pos0=np.asarray(d["pos0"]), lag=lag, gain={}, fix={}, high=np.unique(np.concatenate([d.get("hum", ()), np.round(np.abs(f[(np.abs(f) >= 322) & (np.abs(f) < 780) & (c.size > .2) & (c.dd == 0)]), 1)])),
                        dir=np.where(c.dd[js] == 1, np.sign(r[c.src[js]]), 1.))); s.free(s.D[-1]); return s.D[-1]
    def free(s, d): fl, may = d["may"]; S = np.square(s.local) @ may; u = S > 1e-5; d["f"], d["Sl"], d["fix"] = fl[u], S[u], {}      # what one wall may have of its own
    def T(s, d, k):
        """the catalogue's lines on axis k -> per um of each wave, and its change with the MECH numbers (m x 9)"""
        js, fs, c = d["js"], d["fs"], s.cat; T, Tt, Tw, Tz = np.zeros((4, len(js)), complex); lag = d["lag"] @ s.x[s.iM:s.iC]; rot = s.x[s.iM + RO:s.iM + RO + 2]
        for kind in "cvei":
            u = c.kind[js] == kind
            if u.any(): te = s.x[s.iM + TE + (kind == "i")]; t = lambda r: transfer(s.q, r, middle(d["w"]), fs[u], k, kind, c.kap[js[u]]); a, b = t(rot); T[u] = a + b * te; Tt[u] = b; Tw[u] = ((lambda a, b: a + b * te)(*t((rot[0] + .1, rot[1]))) - T[u]) / .1; Tz[u] = ((lambda a, b: a + b * te)(*t((rot[0], rot[1] + 1e-3))) - T[u]) / 1e-3
        ph = np.where((c.belt[js] == 0) | (k == 0), .5, -.5) * np.exp(1j * TAU * c.kap[js] * (d["pos0"] - lag)[c.src[js]]) * d["dir"]; D = (-1j * TAU * c.kap[js] * T * ph)[:, None] * d["lag"][c.src[js]]; D[:, TE], D[:, PU] = (Tt * ph * u for u in (c.kind[js] != "i", c.kind[js] == "i")); D[:, RO], D[:, RO + 1] = Tw * ph, Tz * ph; lo = current(fs); g = 1 / (1 - (1 + s.x[s.iM + RO + 2]) * lo); D[:, RO + 2] = T * ph * lo * g * g; D[:, :RO + 2] *= g[:, None]; return T * ph * g, D
    def th(s): return s.x[:s.m] + 1j * s.x[s.m:2 * s.m]
    def shapes(s, sp):
        """swing of both spans and its square on every wall, at 200 mm length"""
        N = max(len(d["way"]) for d in s.D); P = np.stack([np.concatenate([d["way"], np.repeat(d["way"][-1:], N - len(d["way"]), 0)]) for d in s.D], 1)
        off = np.array([(d["pos0"] - d["lag"] @ s.x[s.iM:s.iC])[:2] - (d["way"][PRE].sum(), d["way"][PRE, 0] - d["way"][PRE, 1]) for d in s.D]); y = P[:, :, 1:]; u = swing(1 / PITCH, np.stack([P.sum(2), P[:, :, 0] - P[:, :, 1]], 2) + off, y, sp); g = 200. / np.maximum(sp[1] + y, 10.); return u * g, u * u * g
    def _span_columns(s, d, i, k, sh, h):
        """whitened acceleration along axis k that the swing of motor A's span, its square, and the same of motor B give per um"""
        w = d["w"]; n = d["n"] + PRE; N = 256 * math.ceil(1.5 * n / 256); key = (k, N)
        if key not in d["gain"]: f = np.fft.fftfreq(N, 1 / FS); f[0] = 1e-3; j = np.arange(len(h)) - len(h) // 2; H = np.zeros(N); H[j] = h; d["gain"][key] = f, gain(s.q[k], w, f, k) * np.fft.fft(H).real
        r = rates(w); U = np.stack([sh[j][:n, i, a] * (.5 if a == 0 or k == 0 else -.5) * (abs(r[a]) > 1. and abs(r[a]) * (j + 1) / PITCH < 322) for a in (0, 1) for j in (0, 1)]); f, G = d["gain"][key]; return np.fft.ifft(np.fft.fft(U, N) * G * rotor(s.x[s.iM + RO:], f) / (1 - (1 + s.x[s.iM + RO + 2]) * current(f)))[:, PRE:n].T
    def _turned(s, d, i, sh, ct):
        """The motors' own waves stay with the rotor, and that is not quite where the command is: it gives way to what pushes it, and turns against the belts' waves when these are cancelled.
        What this changes in the whitened acceleration, for both axes, with the waves as known by now"""
        w, n, js, c = d["w"], d["n"], d["js"], s.cat; own = np.isin(c.kind[js], ("c", "v")); th = s.th()[js]; t = np.arange(n) / FS; E = np.exp(1j * TAU * np.outer(t, d["fs"])); r = rates(w); N = 256 * math.ceil(1.3 * n / 256); f = np.fft.rfftfreq(N, 1 / FS); f[0] = 1e-3; ph = []; sp = []; go = []
        rot = lambda f: rotor(s.x[s.iM + RO:], f) / (1 - (1 + s.x[s.iM + RO + 2]) * current(f)); lag = d["lag"] @ s.x[s.iM:s.iC]; at = np.exp(1j * TAU * c.kap[js] * (d["pos0"] - lag)[c.src[js]]) * d["dir"]; out = []
        for k in (0, 1): Q = turn(s.q[k], w, d["fs"], k); ph.append(np.where((c.belt[js] == 0) | (k == 0), .5, -.5) * at); go.append(((E * (Q * s.T(d, k)[0] - ph[k] * ~own)) @ th).real)
        if s.spans and sh is not None: g = np.array([(abs(r[a]) > 1. and abs(r[a]) * (j + 1) / PITCH < 322) * ct[2 * a + j] for a in (0, 1) for j in (0, 1)]); S = [(sh[j][PRE:PRE + n, i, a] * g[2 * a + j]).real for a in (0, 1) for j in (0, 1)]; A, B = S[0] + S[1], S[2] + S[3]; sp = [(A + B) / 2, (A - B) / 2]
        u = np.nonzero(own)[0]; kap = TAU * 1e-3 * c.kap[js[u]]; src = c.src[js[u]]; TH = [s.T(d, k)[0][u] * th[u] for k in (0, 1)]; Eu = E[:, u]
        for a in (0, 1):                       # at 45 degrees one motor stands. Its own wave does nothing but to change its stiffness by some percent
            if abs(r[a]) <= 1.: z = np.nonzero((c.kind == "c") & (c.belt == a) & (c.dd == 0))[0]; kap = np.append(kap, TAU * 1e-3 * c.kap[z]); src = np.append(src, c.src[z]); Eu = np.concatenate([Eu, np.ones((n, len(z)))], 1); TH = [np.append(TH[k], s.th()[z] * (.5 if a == 0 or k == 0 else -.5) * np.exp(1j * TAU * c.kap[z] * (d["pos0"] - lag)[a])) for k in (0, 1)]
        Qs = [turn(s.q[j], w, f, j) for j in (0, 1)]
        slope = [[np.stack([((Eu[:, src == a] * (1j * kap[src == a]) ** p) @ TH[j][src == a]).real for a in (0, 1)], 1) for p in (1, 2)] for j in (0, 1)]; motors = lambda x: np.stack([x[0] + x[1], x[0] - x[1]], 1)
        back = lambda x: (lambda m: np.stack([np.fft.irfft(np.fft.rfft((slope[j][0] * m + .5 * slope[j][1] * m * m).sum(1), N) * Qs[j], N)[:n] for j in (0, 1)]))(np.clip(motors(x), -40, 40))
        for k in (0, 1):                       # with the offsets as in this axis' mean of the passes
            base = np.stack([go[j] + np.fft.irfft(np.fft.rfft(d["both"][k][j], N) * Qs[j] + (np.fft.rfft(sp[j], N) * (Qs[j] * rot(f) - 1) if sp else 0), N)[:n] for j in (0, 1)]); x = base; X, R = [], []
            for _ in range(8):                 # the change of the motors' own waves turns them in its turn: near a resonance much, so not simply step by step (Anderson's mixing)
                r = base + back(x) - x; X.append(x); R.append(r)
                if np.sqrt(np.mean(r * r)) < .02 * np.sqrt(np.mean(base * base)) + .01: break
                if len(R) == 1: x = x + r; continue
                X, R = X[-5:], R[-5:]; dR = np.stack([(b - a).ravel() for a, b in zip(R, R[1:])], 1); dX = np.stack([(b - a).ravel() for a, b in zip(X, X[1:])], 1); g = np.linalg.lstsq(dR, r.ravel(), rcond=1e-6)[0]; x = x + r - ((dX + dR) @ g).reshape(x.shape)
            dev = motors(x); v = ((Eu * TH[k]) * (np.exp(1j * kap * dev[:, src]) - 1)).sum(1).real; sl, h, c0 = s._wall(d, k)[:3]; out.append((white(h, np.fft.irfft(np.fft.rfft(v, N) * gain(s.q[k], w, f, k), N)[:n]) * c0)[sl])
        return out
    def find_spans(s, grid=np.arange(50., 122., 5.), l0=(85., 120.), log=None):
        """rough search for the spans' resonance in what the catalogue leaves over"""
        best = None
        for l in l0:
            for hz in grid:
                sh = s.shapes((hz, l, SPAN0[2])); A, b = np.eye(8), np.zeros(8)
                for i, d in enumerate(s.D):
                    for k in (0, 1): r, C, ci, sl, h, c0 = d["left"][k]; Z = s._span_columns(d, i, k, sh, h)[sl] * c0; Z = np.concatenate([Z.real, -Z.imag], 1); Cz = ci @ (C.T @ Z); v = d["wt"][k] ** 2; A += v * (Z.T @ Z - Cz.T @ Cz); b += v * (Z.T @ r - Cz.T @ (ci @ (C.T @ r)))
                v = b @ np.linalg.solve(A, b)
                if best is None or v > best[0]: best = (v, hz, l)
        s.spans = True; s.x0[s.iS:s.iS + 2] = s.x[s.iS:s.iS + 2] = best[1:]; s.P0[s.iS, s.iS] = 1 / 4. ** 2; s.P0[s.iS + 1, s.iS + 1] = 1 / 20. ** 2
        if log: log("  belt spans: %.0f Hz at 200 mm, %.0f mm at Y0, evidence %.0f" % (best[1], best[2], best[0]))
        return s
    def solve(s, rounds=3):
        for _ in range(rounds): s._step()
        return s
    def _wall(s, d, k):
        """what doesn't change from round to round for one wall and axis: whitener, data, gain of the lines, columns of what is left per wall"""
        if k not in d["fix"]:
            w, n = d["w"], d["n"]; sl = slice(int(s.lead * FS), n - M_ // 2, 2); tt = np.arange(n)[sl] / FS; h = np.convolve(whitener(s.q[k], w, k), HALF); hr = lambda x: np.cos(TAU * np.outer(x, np.arange(len(h)) - len(h) // 2) / FS) @ h; c0 = math.sqrt(d["J"][k]); fr = s.q[k][2] * .88
            y = (white(h, d["z"][k] - np.fft.irfft(np.fft.rfft(d["o"][k], 2 * n) * filt(s.q[k], w, k, 2 * n), 2 * n)[:n]) * c0)[sl]; nu = np.column_stack([np.exp(-tt * TAU * fr * .03) * np.cos(TAU * x * tt + p) for x in (fr * .95, fr, fr * 1.05) for p in (0, np.pi / 2)] + [np.ones(len(tt)), tt - tt.mean()] + [g(TAU * x * tt) for x in d["high"] for g in (np.cos, np.sin)])
            a = gain(s.q[k], w, d["f"], k) * hr(d["f"]) * c0; u = d["Sl"] * np.abs(a) ** 2 * len(tt) > FAINT      # those far below the noise can't matter
            l = np.exp(1j * TAU * np.outer(tt, d["f"][u])) * a[u]; C = np.concatenate([l.real, -l.imag, nu], 1); H = C.T @ C; H[np.diag_indices_from(H)] += np.concatenate([1 / d["Sl"][u], 1 / d["Sl"][u], np.full(nu.shape[1], 1e-9)])
            ci = np.linalg.inv(np.linalg.cholesky(H)); d.setdefault("det", {})[k] = np.log(d["Sl"][u]).sum() - np.log(np.diag(ci)).sum()
            d["fix"][k] = sl, h, c0, y, (np.exp(1j * TAU * np.outer(tt, d["fs"])) * (gain(s.q[k], w, d["fs"], k) * hr(d["fs"]) * c0)).astype(np.complex64), C.astype(np.float32), ci.astype(np.float32)
        return d["fix"][k]
    def _step(s):
        m = s.m; A = np.zeros_like(s.P0); b = np.zeros(len(s.x)); red = []; s.chi = []; s.cost = 0.; th = s.th(); ct = s.x[s.iC:s.iC + 4] + 1j * s.x[s.iC + 4:s.iC + 8]
        if s.spans: sp = s.x[s.iS:s.iS + 3]; sh = s.shapes(sp); e = np.array([.3, 1., .001]); dsh = [s.shapes(sp + e * (np.arange(3) == i)) for i in range(3)]
        else: sh = None
        for i, d in enumerate(s.D):
            d["left"] = []; own = s._turned(d, i, sh, ct) if s.steps else (0., 0.)
            for k in (0, 1):
                sl, h, c0, y, E, C, ci = s._wall(d, k); T, Tm = s.T(d, k); js = d["js"]; g = E * T; y = y - (g @ th[js]).real - own[k]; cols = [g.real, -g.imag, (E @ (th[js][:, None] * Tm)).real]; ix = [js, js + m, np.arange(s.iM, s.iC)]
                if s.spans:
                    Z = s._span_columns(d, i, k, sh, h)[sl] * c0; y = y - (Z @ ct).real; cols += [Z.real, -Z.imag] + [((s._span_columns(d, i, k, x, h)[sl] * c0 - Z) @ ct).real[:, None] / e[j] for j, x in enumerate(dsh)]; ix += [np.arange(s.iC, s.iS + 3)]
                g = np.concatenate(cols, 1); ix = np.concatenate(ix); Cg, Cy = ci @ (C.T @ g), ci @ (C.T @ y); v = d["wt"][k] ** 2; A[np.ix_(ix, ix)] += v * (g.T @ g - Cg.T @ Cg); b[ix] += v * (g.T @ y - Cg.T @ Cy); s.cost += .5 * v * (y @ y - Cy @ Cy); red.append((d, k, y, g, C, ci, ix, sl, h, c0))
        s.lin = s.x.copy(), A, b; e = s.x0 - s.x; b = b + s.P0 @ e; A = A + s.P0; dx = np.linalg.solve(A, b); s.cost += .5 * (e @ s.P0 @ e - b @ dx)      # cost: what this step should bring it down to
        if s.x[s.iS + 2] + dx[s.iS + 2] < .5 * s.x[s.iS + 2]: dx[s.iS + 2] = -.5 * s.x[s.iS + 2]    # damping stays above zero
        s.x = s.x + dx; s.A = A; s.steps += 1
        for d, k, y, g, C, ci, ix, sl, h, c0 in red:
            r = y - g @ dx[ix]                 # its size against what noise and this wall's own waves together should give
            c = ci.T @ (ci @ (C.T @ r)); e2 = max(r @ r - r @ (C @ c), 0) / (.83 * len(r) - 8); s.chi.append((d["w"][0], d["w"][1], k, e2)); d["left"].append((r, C, ci, sl, h, c0))
        s.chi = np.array(s.chi); ty = [np.median(s.chi[s.chi[:, 2] == k, 3]) for k in (0, 1)]      # weights: the noise as it is on a typical wall of that axis, less where a wall fits worse
        for i, d in enumerate(s.D): d["wt"] = [1 / math.sqrt(max(ty[k], s.chi[2 * i + k, 3])) for k in (0, 1)]
    def misfit(s): return [math.sqrt(np.median(s.chi[s.chi[:, 2] == k, 3])) for k in (0, 1)]
    def about(s): return " ".join("%s %.4g" % (n, v) for n, v in zip(MECH, s.x[s.iM:s.iC])) + (" span %.1f Hz %.0f mm %.3f" % tuple(s.x[s.iS:s.iS + 3]) if s.spans else "")
    def rotor(s, prior, sig):
        """what the waves say about the rotor, as knowledge for the response"""
        p, g = [x.copy() for x in prior], [x.copy() for x in sig]
        for x, y in zip(p, g): x[:2] = s.x[s.iM + RO:s.iM + RO + 2]; y[:2] = 2.5, .004
        return p, g
    def near(s, q): return [np.concatenate([s.x[s.iM + RO:s.iM + RO + 2], p[2:]]) for p in q]
    def state(s): return s.x.copy(), s.A.copy(), s.spans, s.local
    def likely(s):
        """how unlikely all these walls are with what is taken as known (minus the logarithm, up to a constant), near s.x"""
        x, st, wt = s.x.copy(), s.steps, [d["wt"] for d in s.D]; s._step(); v = s.cost + .5 * (np.linalg.slogdet(s.A)[1] - np.linalg.slogdet(s.P0)[1]) + sum(d["det"][k] for d in s.D for k in (0, 1)); s.x, s.steps = x, st; [d.update(wt=w) for d, w in zip(s.D, wt)]; return v
    def settle(s, log=None):
        """How much walls differ from each other, and how large each kind of wave may be, is not assumed: what makes the measurements most likely (marginal likelihood)"""
        some, s.D, seen, at = s.D, s.D[::3], {}, [3, 3]; grid = (.0032, .008, .02, .05, .125)
        def cost(at):
            if at not in seen: s.local = (grid[at[0]], grid[at[1]], s.local[2]); [s.free(d) for d in s.D]; seen[at] = s.likely()
            return seen[at]
        for i in (1, 0, 1):
            while True:
                b = min((tuple(min(max(a + m * (k == i), 0), 4) for k, a in enumerate(at)) for m in (0, -1, 1)), key=cost)
                if list(b) == at: break
                at = list(b)
        s.D = some; s.local = (grid[at[0]], grid[at[1]], s.local[2]); [s.free(d) for d in s.D]
        s._step(); l, Ad, bd = s.lin; e = s.x0 - l; z = {}; c = s.cat; r = c.kap * REV; own = np.isin(c.kind, ("c", "v")); side = np.where(own, np.abs(c.kap * ECYC - np.round(c.kap * ECYC)) > 1e-6, np.abs(c.kap * PITCH - np.round(c.kap * PITCH)) > 1e-6); K = {(k, a, b): np.nonzero((c.kind == k) & (c.dd == a) & (side == b))[0] for k in "cvei" for a in (0, 1) for b in (False, True)}; K = {k: np.concatenate([j, j + s.m]) for k, j in K.items() if len(j)}; P = s.P0.copy()
        def evidence(z):
            Q = P.copy()
            for k, x in z.items(): Q[K[k], K[k]] /= x * x
            g = bd + Q @ e; return .5 * (np.linalg.slogdet(Q)[1] - np.linalg.slogdet(Ad + Q)[1] + g @ np.linalg.solve(Ad + Q, g) - e @ Q @ e) - .5 * sum((math.log(x) / 1.5) ** 2 for x in z.values()), Q
        z = dict.fromkeys(K, 1.)
        for _ in (0, 1):
            for k in K: z = max(({**z, k: v} for v in (.03, .1, .3, 1., 3.)), key=lambda z: evidence(z)[0])
        s.P0 = evidence(z)[1]
        if log: log("  walls' own share: teeth %.3f, motors %.3f; size against the usual: %s" % (*s.local[:2], " ".join("%s%s%s %g" % (k[0], "'" * k[1], "+-" * k[2], v) for k, v in z.items())))
        return s
    def drift(s, x):
        """what may change in some days and with a power-on, by kind: {kind: covariance}. A belt's waves grow, shrink and move together (wear, tension, creep), the motors' own hardly change"""
        n, m, c = len(x), s.m, s.cat; own = np.isin(c.kind, ("c", "v")); re, im = x[:m], x[m:2 * m]; ct = x[s.iC:s.iC + 8]; M = s.iM
        def grow(u, r): q = np.zeros(n); q[:m], q[m:2 * m] = re * u * r, im * u * r; return np.outer(q, q)
        def move(u, r): q = np.zeros(n); q[:m], q[m:2 * m] = -TAU * c.kap * im * u * r, TAU * c.kap * re * u * r; return np.outer(q, q)
        def each(u, r): q = np.zeros(n); q[:2 * m] = np.tile(np.hypot(re, im) * u * r, 2); return np.diag(q * q)
        def one(at, r): q = np.zeros(n); q[np.asarray(at)] = r; return np.diag(q * q)
        e, i = [(c.kind == "e") & (c.belt == a) for a in (0, 1)], [(c.kind == "i") & (c.belt == a) for a in (0, 1)]
        return {"motors' waves": sum(grow(own & (c.belt == a), .01) for a in (0, 1)) + each(own, .002), "teeth's size": sum(grow(u, .05) for u in e + i), "teeth's place": sum(move(u, .01) for u in e) + move(c.kind == "i", .01), "each tooth wave": each(~own, .02),
                "friction": one(range(M, M + TE), (.001, .001, .0003, 1e-5, .0003, 5e-6)), "tension": one((M + TE, M + PU), 1.5), "rotor": one(range(M + RO, M + RO + 3), (2., .003, .03)), "spans": one(range(s.iC, s.iC + 8), .02 * np.tile(np.hypot(ct[:4], ct[4:]), 2)) + one(range(s.iS + 1, s.iS + 3), (1., .2 * x[s.iS + 2])), "spans' tune": one(s.iS, .03 * x[s.iS])}
    def follow(s, state, rounds=3, log=None):
        """The waves some days and a power-on later. How far each kind of drift went is not assumed: the scales are taken that make the new measurement most likely (marginal likelihood)."""
        x, A, s.spans = state[:3]; w = np.zeros(len(x)); w[:2 * s.m] = w[s.iC:s.iC + 8] = 1e-6; V = np.linalg.inv(A) + np.diag(w); s.x0, s.x = x.copy(), x.copy(); K = s.drift(x); z = dict.fromkeys(K, 1.); know = lambda z: np.linalg.inv(V + sum(z[k] ** 2 * K[k] for k in K)); best = None
        if s.spans:                            # their resonance may have moved by more than its width: too far to find it step by step
            for hz in x[s.iS] * np.arange(.9, 1.0601, .01):
                s.x = x.copy(); s.x[s.iS] = hz; s.x0 = s.x.copy(); s.P0 = know(z); s.P0[s.iS, s.iS] += 1 / .3 ** 2; [d.update(wt=[1., 1.]) for d in s.D]; s._step(); v = s.cost + .5 * ((hz - x[s.iS]) / (.03 * x[s.iS])) ** 2
                if best is None or v < best[0]: best = v, s.x.copy()
            s.x = best[1]; s.x0 = x.copy(); [d.update(wt=[1., 1.]) for d in s.D]
            if log: log("  spans' resonance near %.1f Hz, was %.1f" % (s.x[s.iS], x[s.iS]))
        s.P0 = know(z); s.solve(rounds)
        for _ in (0, 1):
            l, Ad, bd = s.lin; e = s.x0 - l
            def evidence(z): P = know(z); g = bd + P @ e; return .5 * (np.linalg.slogdet(P)[1] - np.linalg.slogdet(Ad + P)[1] + g @ np.linalg.solve(Ad + P, g) - e @ P @ e) - .5 * sum((math.log(v) / 1.5) ** 2 for v in z.values())       # scales far from usual need a reason
            for _ in (0, 1):
                for k in K: z = max((dict(z, **{k: v}) for v in (.1, .3, 1., 3., 9.)), key=evidence)
            s.P0 = know(z); s.solve(2)
        if log: log("  drift against the usual: " + ", ".join("%s %g" % (k, v) for k, v in z.items()))
        return s
    def _seen(s, d):
        """what one um of everything unknown adds to what the eye sees on a wall: rows (weighted um, one per line and per part of it) x unknowns"""
        w, js, fs, c = d["w"], d["js"], d["fs"], s.cat; C, S = rad(w); g = [gain(s.q[k], w, fs, k) / (-(TAU * fs) ** 2 * 1e-3 * np.exp(-1j * TAU * fs * s.q[k][8])) * (1 + math.sqrt(2) * 1j * fs / SENSOR - (fs / SENSOR) ** 2) for k in (0, 1)]; T = [s.T(d, k) for k in (0, 1)]; th = s.th()[js]
        along = [C, S]; across = [-S, C]; wide = 1j * TAU * fs / w[0] * WIDTH / 2       # sideways, and the line gets wider where the head is slower along the wall
        Lt = sum((across[k] + along[k] * wide) * g[k] * T[k][0] for k in (0, 1)); Lm = sum(((across[k] + along[k] * wide) * g[k])[:, None] * T[k][1] for k in (0, 1)) * th[:, None]; e = eye(np.abs(fs), w[0]); G = np.zeros((len(js), len(s.x)), complex); G[np.arange(len(js)), js] = Lt; G[np.arange(len(js)), s.m + js] = 1j * Lt; G[:, s.iM:s.iC] = Lm; G *= e[:, None]
        if s.spans:                            # both spans swinging steadily, as resonant as they are at this place
            ct = s.x[s.iC:s.iC + 4] + 1j * s.x[s.iC + 4:s.iC + 8]; sp = s.x[s.iS:s.iS + 3]; r = rates(w); pos = (d["pos0"] - d["lag"] @ s.x[s.iM:s.iC])[:2]; rows, at = [], []
            for a in (0, 1):
                for j in (0, 1):
                    f = (j + 1) * r[a] / PITCH
                    if abs(r[a]) <= 1. or not 8 < abs(f) < 322: continue
                    def u(q): l = max(q[1] + middle(w)[1], 10.); w0 = q[0] * 200. / l; z = r[a] / PITCH / w0; return (200. / l / (1 - z * z + 2j * q[2] * z)) ** (j + 1)
                    fa = np.array([f]); g = [(gain(s.q[k], w, fa, k) / (-(TAU * fa) ** 2 * 1e-3 * np.exp(-1j * TAU * fa * s.q[k][8])) * (1 + math.sqrt(2) * 1j * fa / SENSOR - (fa / SENSOR) ** 2) * rotor(s.x[s.iM + RO:], fa) / (1 - (1 + s.x[s.iM + RO + 2]) * current(fa)))[0] * (.5 if a == 0 or k == 0 else -.5) for k in (0, 1)]
                    see = sum((across[k] + along[k] * 1j * TAU * f / w[0] * WIDTH / 2) * g[k] for k in (0, 1)) * np.exp(1j * TAU * (j + 1) / PITCH * pos[a]) * eye(abs(f), w[0]); row = np.zeros(len(s.x), complex); i = 2 * a + j; row[s.iC + i], row[s.iC + 4 + i] = see * u(sp), 1j * see * u(sp); h = (.015 * sp[0], .05 * sp[1], .2 * sp[2]); row[s.iS:s.iS + 3] = [see * ct[i] * (u(sp + h[m] * (np.arange(3) == m)) - u(sp - h[m] * (np.arange(3) == m))) / (2 * h[m]) for m in range(3)]; rows.append(row); at.append(f)
            if rows: G, fs = np.concatenate([G, np.array(rows)]), np.concatenate([fs, at])
        G = np.where(fs[:, None] < 0, G.conj(), G); u = np.round(np.abs(fs), 1); G = np.stack([G[u == x].sum(0) for x in np.unique(u)]); return np.concatenate([G.real, G.imag])
    def design(s, cands, prints, seconds, V, log=None):
        """Which walls to drive, for at most so many seconds, so that the walls to come (any speed, any direction) are known best where they are known worst"""
        info = []; Z = Waves(s.q, s.local); Z.x = s.x.copy(); Z.spans = s.spans; Z.A = s.A
        for w in cands: Z.add([blank(w)])
        sp = Z.x[Z.iS:Z.iS + 3]; e = np.array([.3, 1., .001]); sh = [Z.shapes(sp)] + [Z.shapes(sp + e * (np.arange(3) == i)) for i in range(3)] if s.spans else None
        for i, d in enumerate(Z.D): H = sum(Z._normal(d, i, k, sh) for k in (0, 1)); u = np.nonzero(H.any(0))[0]; g = np.sqrt(H[u, u]); l, U = np.linalg.eigh(H[np.ix_(u, u)] / np.outer(g, g)); a = l > 1e-7 * l[-1]; info.append((u, g[:, None] * U[:, a] * np.sqrt(l[a])))
        cost = np.array([math.hypot(w[5] - w[3], w[6] - w[4]) / w[0] + .9 for w in cands]); seen = []
        for w in prints: X = Waves(s.q); X.x, X.spans = s.x, s.spans; seen.append(X._seen(X.add([blank(w)])))
        out = []; left = seconds; P = np.linalg.inv(V); worst = lambda V: np.array([np.sum((L @ V) * L) for L in seen]); start = worst(V)
        if seconds == math.inf:                # all of them
            for u, U in info: P[np.ix_(u, u)] += U @ U.T
            V = np.linalg.inv(P); left = -1.; out = cands
        while True:
            v = worst(V); B = np.concatenate([L * a for L, a in zip(seen, (v / v.max()) ** 1.5)]); VB = V @ B.T; W = VB @ VB.T; best = None       # those known worst count most
            for i, (u, U) in enumerate(info):
                if cost[i] > left or cands[i] in out: continue        # the same wall again shows the same uneven teeth
                G = np.sum(np.linalg.solve(np.eye(U.shape[1]) + U.T @ V[np.ix_(u, u)] @ U, U.T @ W[np.ix_(u, u)]) * U.T) / cost[i]
                if best is None or G > best[0]: best = G, i
            if best is None: break
            i = best[1]; out.append(cands[i]); left -= cost[i]; u, U = info[i]; P[np.ix_(u, u)] += U @ U.T; V = np.linalg.inv(P)
        if log: v = worst(V); j = int(np.argmax(v)); log("  design: %d walls, %.0f s; waves seen on walls to come within %.1f um (worst: %g mm/s at %g deg), before %.1f" % (len(out), sum(math.hypot(w[5] - w[3], w[6] - w[4]) / w[0] + .9 for w in out), 2 * math.sqrt(2 * v[j]), prints[j][0], prints[j][1], 2 * math.sqrt(2 * start.max())))
        return out, V
    def _normal(s, d, i, k, sh):
        """what one wall tells: normal matrix, less what goes into the wall's own waves"""
        sl, h, c0, y, E, C, ci = s._wall(d, k); T, Tm = s.T(d, k); js = d["js"]; m = s.m; g = E * T; cols = [g.real, -g.imag, (E @ (s.th()[js][:, None] * Tm)).real]; ix = [js, js + m, np.arange(s.iM, s.iC)]
        if s.spans: Z = [s._span_columns(d, i, k, x, h)[sl] * c0 for x in sh]; ct = s.x[s.iC:s.iC + 4] + 1j * s.x[s.iC + 4:s.iC + 8]; cols += [Z[0].real, -Z[0].imag] + [((x - Z[0]) @ ct).real[:, None] / e for x, e in zip(Z[1:], (.3, 1., .001))]; ix += [np.arange(s.iC, s.iS + 3)]
        g = np.concatenate(cols, 1); ix = np.concatenate(ix); Cg = ci @ (C.T @ g); H = np.zeros((len(s.x),) * 2); H[np.ix_(ix, ix)] = g.T @ g - Cg.T @ Cg; d["fix"].clear(); return H
WIDTH = .45                                    # mm: width of a printed line
def eye(f, v, distance=300.):
    """how much a wave of 1 um shows on a wall, against one of 2 mm: slope of the wall times the eye's contrast sensitivity (Mannos & Sakrison 1974),
    and the nozzle's edge irons over some tenths of a mm"""
    q = lambda wl: (lambda c: 2.6 * (.0192 + .114 * c) * np.exp(-(.114 * c) ** 1.1) / wl)(distance * math.pi / 180 / wl) * np.maximum(np.abs(np.sinc(np.minimum(.3 / wl, 1.))), .05); return q(v / np.maximum(f, 1e-3)) / q(2.02)
def blank(w, pause=.15):
    """a wall as cut() would return it, if nothing at all had been measured"""
    v = w[0]; L = math.hypot(w[5] - w[3], w[6] - w[4]); h = (L / 2 - v * v / (2 * ACC)) / v - .004; first = v / ACC + .004; walk = way(first - BACK + np.arange(int((2 * h + BACK) * FS) + 1) / FS, w, None, pause); p0 = walk[int(BACK * FS), :2]; N = int(2 * h * FS)
    return dict(w=w, n=N, z=np.zeros((2, N)), o=np.zeros((2, N)), way=walk[:int(BACK * FS) + N, :2], pos0=(p0[0] + p0[1], p0[0] - p0[1], p0[0]))
def lines(f, w, floor, teeth=1., motors=1.):
    """expected size (um rms) of what the catalogue can't know in one mode at frequency f: bands around the lines, and a low floor"""
    S = np.full(len(f), 1e-12)
    for i, r in enumerate(rates(w)):
        r = abs(r)
        if r < 1: continue
        wl = r / np.maximum(f, 1e-3); S += (floor[0] * ((wl > 1.7) & (wl < 15.))) ** 2 + (floor[1] * (wl > .15)) ** 2
        for lam, sz, a in ((PITCH, (1., .3, .15, .05), teeth),) + (((ECYC, (1., 1., .3, .5), motors),) if i < 2 else ()):
            for k, x in enumerate(sz, 1): S += (a * x) ** 2 * np.exp(-.5 * ((f - r * k / lam) / max(r / REV * .8, .5)) ** 2)
    return S

# ---------------------------------------------------------------- the printer's model: what the motors do against all this
def to_host(W, home, smallest=.01, vmax=330.):
    """The catalogue as [wall_waves] model: per motor, wave and direction a polynomial of speed (the exact answer is one of second order, but for the belt's own spring in the idlers' part)"""
    c = W.cat; th = W.th(); rows = {"stepper_x": {}, "stepper_y": {}}; v = np.linspace(-vmax * 1.4142, vmax * 1.4142, 401); mech = W.x[W.iM:W.iC]
    def fit(kap, t):                           # -> 2 x ORDER: back, forward
        out = []
        for d in (-1, 1): u = (np.abs(kap * v) < 345) & (v * d > 5); f = kap * v[u]; out.append(np.linalg.lstsq(np.vander(v[u] / 100, ORDER, increasing=True), t(f) / (1 - (1 + mech[RO + 2]) * current(f)), rcond=None)[0])
        return np.array(out)
    def put(a, ref, kap, co, turns=False): r = list(rows.values())[a].setdefault((ref, float(kap)), np.zeros((2, ORDER), complex)); r -= co * ((-1,), (1,)) if turns else co
    for j in range(W.m):
        t = [fit(c.kap[j], lambda f: (lambda a, b: a + b * mech[TE + (c.kind[j] == "i")])(*transfer(W.q, mech[RO:], (130., 130.), f, k, c.kind[j], c.kap[j]))) for k in (0, 1)]
        if c.src[j] == 2: sg = 1 if c.belt[j] == 0 else -1; [put(a, 1, c.kap[j], th[j] * co, c.dd[j]) for a, co in enumerate(((t[0] + sg * t[1]) / 2, (t[0] - sg * t[1]) / 2))]
        else: put(c.belt[j], 4 if c.kind[j] in "cv" else 0, c.kap[j], th[j] * (t[0] + t[1]) / 2, c.dd[j])
    par = dict(zip(MECH[:TE], mech))
    if W.spans:
        ct = W.x[W.iC:W.iC + 4] + 1j * W.x[W.iC + 4:W.iC + 8]; par.update(zip(("span_hz", "span_l0", "span_z"), W.x[W.iS:W.iS + 3]))
        for a in (0, 1):
            for j in (0, 1): put(a, 2 + j, (j + 1) / PITCH, ct[2 * a + j] * fit((j + 1) / PITCH, lambda f: rotor(mech[RO:], f)))
    out = {n: [[ref, 1 / kap] + [round(float(x), 6) for x in np.concatenate([r[0].real, r[1].real, r[0].imag, r[1].imag])] for (ref, kap), r in q.items() if np.abs(r @ (1., .5, .25, .125)).max() > smallest or ref in (2, 3)] for n, q in rows.items()}
    out["home"] = [float(x) for x in home]; out["params"] = {k: float(x) for k, x in par.items()}; return out
def clock(pairs, q, lead=.03):
    """how much later than in the capture q came from this capture's accelerometer clock runs (s)"""
    num = den = 0.
    for w, o, z in pairs:
        n = o.shape[1]; sl = slice(int(lead * FS), n - 32)
        for k in (0, 1):
            h = whitener(q[k], w, k); O = np.fft.rfft(o[k], 2 * n); G = filt(q[k], w, k, 2 * n); f = np.fft.rfftfreq(2 * n, 1 / FS); e = white(h, z[k] - np.fft.irfft(O * G, 2 * n)[:n])[sl]; g = white(h, np.fft.irfft(-1j * TAU * f * O * G, 2 * n)[:n])[sl]; num += g @ e; den += g @ g
    return num / den
