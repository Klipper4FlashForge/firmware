#!/usr/bin/env python3
"""Calibrates [wall_waves] on a real printer. Runs on a PC with Python 3, numpy and gcc (Linux or WSL).
Needs the VFA_MODE=noflash package on the printer and the same Klipper on this PC (see README.md here).
    python3 calibrate_waves.py calibrate FOLDER   about 10 minutes of moving: home once, then three drives, one after the other
    python3 calibrate_waves.py check FOLDER       after each power-on: home, two drives of about a minute
Each time it writes a G-code file (and the model so far) into FOLDER; put both where the printer keeps its G-code, start the file, and copy the
recording it makes back into FOLDER (--printer ADDRESS copies both ways through Moonraker). Start each file with M23 and M24 in the console, never with a
Print button: that prepares a print, which homes again. At the end FOLDER/wall_waves.cfg holds the section for the printer. Nothing is printed.
NOT TRIED ON A REAL PRINTER: only against the simulated one."""
import argparse, json, math, os, pickle, sys, time, urllib.error, urllib.parse, urllib.request
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import numpy as np, solver as S, wallfit as F

# A started file is a print job to this firmware: once it ends, END_PRINT docks the head and switches the motors off, unless the job says that is done.
# The idle timeout switches them off too, while the PC calculates.
KEEP = ["SET_GCODE_VARIABLE MACRO=_FF_JOB VARIABLE=ended VALUE=1", "SET_IDLE_TIMEOUT TIMEOUT=86400"]
def upload(printer, path):
    with open(path, "rb") as f: data = f.read()
    edge = "wallwaves" + os.urandom(8).hex(); part = '--%s\r\nContent-Disposition: form-data; name="%s"%s\r\n\r\n'
    body = (part % (edge, "root", "") + "gcodes\r\n" + part % (edge, "file", '; filename="%s"' % os.path.basename(path))).encode() + data + ("\r\n--%s--\r\n" % edge).encode()
    urllib.request.urlopen(urllib.request.Request("http://%s/server/files/upload" % printer, body, {"Content-Type": "multipart/form-data; boundary=" + edge}), timeout=60).read()
def download(printer, name, path):
    """False while the printer has no such file"""
    try: data = urllib.request.urlopen("http://%s/server/files/gcodes/%s" % (printer, urllib.parse.quote(name)), timeout=60).read()
    except urllib.error.HTTPError as e:
        if e.code == 404: return False
        raise
    except (urllib.error.URLError, OSError): return False
    with open(path + ".part", "wb") as f: f.write(data)
    os.replace(path + ".part", path); return True

class RealPrinter:
    """what solver.py asks a printer for, by way of files"""
    def __init__(s, folder, where, chip="lis2dw", name="drive", wait=None, printer=None): s.dir, s.where, s.chip, s.name, s.n, s.home, s.first_home, s.fw, s.seconds, s.wait = folder, where, chip, name, 0, None, None, {}, 0., wait or s.ask; s.printer = printer
    def ask(s, gcode, record):
        if s.printer:
            for f in (s.model, gcode): f and upload(s.printer, s.dir + "/" + f)
            print("\n-> in the printer's console, type:\nM23 %s\nM24\n(the recording is fetched by itself)" % gcode, flush=True)
        else: print("\n-> put %s%s from %s into %s on the printer. In its console, type:\nM23 %s\nM24\nWhen it stops, copy %s/%s into %s" % (gcode, " and " + s.model if s.model else "", s.dir, s.where, gcode, s.where, record, s.dir), flush=True)
        while not os.path.exists(s.dir + "/" + record):
            time.sleep(2)
            if s.printer: download(s.printer, record, s.dir + "/" + record)
    def drive(s, gcode, model=None):
        for line in gcode.splitlines():
            for w in line.split():
                k = "XY".find(w[0]) * 2
                if line[0] == "G" and k >= 0 and not F.BOX[k] <= float(w[1:]) <= F.BOX[k + 1]: raise ValueError("this move leaves the safe area: " + line)
        s.n += 1; f = "%s%d" % (s.name, s.n); s.model = model and f + "-model.json"
        if model: json.dump(dict(model, home=s.first_home or s.home), open("%s/%s" % (s.dir, s.model), "w"))
        head = KEEP + ["SET_WALL_WAVES ENABLE=1 GAIN=1 MODEL=%s/%s" % (s.where, s.model) if model else "SET_WALL_WAVES ENABLE=1 GAIN=1 MODEL=", "WALL_WAVES_RECORD CHIP=%s" % s.chip]
        open("%s/%s.gcode" % (s.dir, f), "w").write("\n".join(head) + "\n" + gcode + "M400\nWALL_WAVES_RECORD FILE=%s/%s-record.json\nSET_VELOCITY_LIMIT ACCEL=5000\n" % (s.where, f)); s.wait(f + ".gcode", f + "-record.json"); d = json.load(open("%s/%s-record.json" % (s.dir, f))); s.home = d["home"]; return d
    def run(s, gcode, extra_cfg=""):
        m = [l[7:] for l in extra_cfg.splitlines() if l.startswith("model: ")]; d = s.drive(gcode, json.loads(m[0]) if m else None); q = np.array(d["moves"]); a = np.array(d["accel"]); t = np.arange(q[0, 0], q[-1, 0] + q[-1, 1], 2e-4)
        i = np.clip(np.searchsorted(q[:, 0], t, "right") - 1, 0, len(q) - 1); u = np.minimum(t - q[i, 0], q[i, 1]); way = (q[i, 2] + .5 * q[i, 3] * u) * u; x, y = q[i, 4] + q[i, 6] * way, q[i, 5] + q[i, 7] * way; s.seconds += t[-1] - t[0]
        return dict(accel_t=a[:, 0], accel=a[:, 1:3], motor=dict(t=t, cA=x + y, cB=x - y))
    def home_angle(s):
        if s.home is None: s.drive("G4 P300\n")
        return [e * h * 2 * math.pi / F.ECYC for e, h in zip((1, -1), s.home)]
def calibrate(p, log): st = S.calibrate(p, log=log); st["home"] = p.home; pickle.dump(st, open(p.dir + "/calibration.pkl", "wb")); return st["model"], p.home
def check(p, log): st = pickle.load(open(p.dir + "/calibration.pkl", "rb")); p.first_home = st["home"]; m, _ = S.check(st, p, log=log); return m, st["home"]
def write(p, model, home): open(p.dir + "/wall_waves.cfg", "w").write("[wall_waves]\nmodel: %s\n" % json.dumps(dict(model, home=home))); print("wrote %s/wall_waves.cfg after %.0f s of moving" % (p.dir, p.seconds))
if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); ap.add_argument("what", choices=("calibrate", "check")); ap.add_argument("folder"); ap.add_argument("--where", default="/usr/data/gcodes", help="folder of the G-code files on the printer"); ap.add_argument("--printer", metavar="ADDRESS", help="the printer's IP address, to copy the files through Moonraker"); ap.add_argument("--chip", default="lis2dw"); a = ap.parse_args(); os.makedirs(a.folder, exist_ok=True)
    say = lambda x: "response" in x or print(x, flush=True); p = RealPrinter(a.folder, a.where, a.chip, a.what + time.strftime("-%m%d%H%M-"), printer=a.printer and (a.printer if ":" in a.printer else a.printer + ":7125")); write(p, *globals()[a.what](p, say))
