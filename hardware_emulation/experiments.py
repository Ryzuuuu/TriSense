"""Experiments on the virtual board in virtual time. Usage: experiments.py <name>. Drivers and engine are unmodified."""
import contextlib
import io
import json
import math
import os
import random
import sys
from collections import deque
from concurrent.futures import ProcessPoolExecutor

import numpy as np

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from hardware_emulation.board import Board, HCSR04, VirtualClock, WiringError, install, speed_of_sound

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "results")
LABELS = ("left", "center", "right")


class Rig:
    """Board, three sensors and the real driver functions."""

    def __init__(self, scene, seed=0, temp=20.0, noise=0.0, call_s=5e-6, stall_rate=0.0, stall_ms=0.0):
        rng = random.Random(seed)
        self.clock = VirtualClock(call_s, stall_rate, stall_ms / 1000.0, rng)
        self.clock.t = 10.0 + rng.random() * 0.2         # random phase between walk and loop
        self.board = install(Board(self.clock))
        import config
        import distance
        import gpio_setup
        gpio_setup.GPIO = self.board
        self.sensors = {}
        for lb, trig, echo in config.SENSORS:
            self.sensors[lb] = HCSR04(lb, scene, temp, noise, rng)
            self.board.attach(self.sensors[lb], trig, echo)
        with contextlib.redirect_stdout(io.StringIO()):
            gpio_setup.setup()
        self.read, self.poll = distance.read_all_sensors, config.POLL_INTERVAL_S

    def cycles(self, engine, until):
        """The loop of sensor_loop.py, without printing: read, decide, wait for the next slot."""
        nxt = self.clock.monotonic()
        while self.clock.t < until:
            t0 = self.clock.t
            r = self.read()
            t = self.clock.monotonic()
            yield t0, t, r, engine.step(r, t)
            nxt += self.poll
            if self.clock.t > nxt + self.poll:
                nxt = self.clock.t
            self.clock.sleep(max(0.0, nxt - self.clock.t))


class StampedEngine:
    """Time stamped filter of the paper on the same readings. own=True uses the time of each reading, not of the loop."""

    def __init__(self, rig, own):
        self.rig, self.own = rig, own
        self.st = {lb: dict(raw=deque(maxlen=3), ld=None, lt=None, v=None) for lb in LABELS}

    def step(self, readings, now):
        out = []
        for lb in LABELS:
            s, m = self.st[lb], readings[lb]
            sens = self.rig.sensors[lb]
            t = 0.5 * (sens.rise + sens.fall) if self.own else now
            ttc = d = None
            if m is not None and 2 <= m <= 400:
                s["raw"].append((m, t))
            elif s["raw"] and now - s["raw"][-1][1] > 0.6:
                s.update(raw=deque(maxlen=3), ld=None, lt=None, v=None)
            if s["raw"]:
                d, tm = sorted(s["raw"])[len(s["raw"]) // 2]
                if len(s["raw"]) == 3:
                    if s["lt"] is not None and tm > s["lt"]:
                        i = (s["ld"] - d) / (tm - s["lt"])
                        s["v"] = i if s["v"] is None else .5 * i + .5 * s["v"]
                    if s["lt"] is None or tm > s["lt"]:
                        s["ld"], s["lt"] = d, tm
                if s["v"] is not None and s["v"] > 15:
                    ttc = d / s["v"] - (now - tm)
            pulse = (ttc is not None and ttc < 1.5) or (d is not None and d < 60)
            out.append(type("S", (), dict(label=lb, distance=d, ttc=ttc, pulse_ms=150 if pulse else None)))
        return out


def make(kind, rig):
    from engine import BlindEngine
    return BlindEngine() if kind == "device" else StampedEngine(rig, kind == "own")


# ---- one job each ---------------------------------------------------------
def accuracy(a):
    temp, d, n = a
    rig = Rig(lambda lb, t: d, seed=int(d), temp=temp)
    r = [rig.read()["center"] for _ in range(n)]
    ok = [x for x in r if x is not None]
    return dict(temp=temp, d=d, none=len(r) - len(ok), mean=float(np.mean(ok)) if ok else None,
                err=float(np.mean(ok) - d) if ok else None, worst=float(np.max(np.abs(np.array(ok) - d))) if ok else None)


def period(a):
    name, dist, n = a
    rig = Rig(lambda lb, t: dist[lb], seed=1)
    t = [c[0] for c in rig.cycles(make("device", rig), rig.clock.t + n * 0.16)]
    p = np.diff(t) * 1000
    return dict(scene=name, median=float(np.median(p)), min=float(p.min()), max=float(p.max()), n=len(p))


def walk(a):
    kind, start, speed, sides, noise, stall_rate, stall_ms, seed = a
    box = {}

    def scene(lb, t):
        if lb == "center":
            return start - speed * (t - box["t0"])
        return sides
    rig = Rig(scene, seed, noise=noise, stall_rate=stall_rate, stall_ms=stall_ms)
    box["t0"] = rig.clock.t - 0.0 + random.Random(seed + 7).random() * 0.1
    hit = box["t0"] + start / speed
    for t0, t, r, st in rig.cycles(make(kind, rig), hit):
        c = [s for s in st if s.label == "center"][0]
        if c.pulse_ms:
            return hit - t
    return 0.0


def still(a):
    kind, stall_rate, stall_ms, seed, secs = a
    rig = Rig(lambda lb, t: 150.0, seed, noise=0.3, stall_rate=stall_rate, stall_ms=stall_ms)
    n = f = bad = lost = 0
    for t0, t, r, st in rig.cycles(make(kind, rig), rig.clock.t + secs):
        n += 1
        f += any(s.pulse_ms for s in st)
        bad += sum(1 for v in r.values() if v is not None and abs(v - 150.0) > 2.0)
        lost += sum(1 for v in r.values() if v is None)
    return n, f, bad, lost


def pole(a):
    """Walk past or into a thin upright pole. The three beams start at the belt and point -30, 0 and 30 degrees."""
    kind, offset, beam, speed, seed = a
    aim, box, start = dict(left=-30.0, center=0.0, right=30.0), {}, 350.0

    def scene(lb, t):
        x = start - speed * (t - box["t0"])
        if x <= 0:
            return None
        ang = math.degrees(math.atan2(offset, x))
        return math.hypot(x, offset) if abs(ang - aim[lb]) <= beam / 2 else None
    rig = Rig(scene, seed, noise=0.3)
    box["t0"] = rig.clock.t + random.Random(seed + 7).random() * 0.1
    hit = box["t0"] + start / speed
    for t0, t, r, st in rig.cycles(make(kind, rig), hit):
        s = [s.label for s in st if s.pulse_ms]
        if s:
            return hit - t, s[0]
    return 0.0, None


# ---- experiments ----------------------------------------------------------
def pmap(f, jobs, chunk=4):
    with ProcessPoolExecutor(3) as ex:
        return list(ex.map(f, jobs, chunksize=chunk))


def summary(x):
    x = np.array(x)
    return dict(mean=float(x.mean()), p5=float(np.percentile(x, 5)), p95=float(np.percentile(x, 95)),
                never=int((x == 0).sum()), n=len(x))


def exp_pins():
    import config
    maps = {"first version": [("center", 13, 19), ("right", 26, 21), ("left", 5, 6)], "current": list(config.SENSORS)}
    res = {}
    for name, sensors in maps.items():
        b, bad = Board(VirtualClock()), []
        b.setmode(b.BCM)
        for lb, trig, echo in sensors:
            for p, d in ((trig, b.OUT), (echo, b.IN)):
                try:
                    b.setup(p, d)
                except WiringError as e:
                    bad.append(f"{lb}: {e}")
        for lb, p in config.MOTORS.items():
            b.setup(p, b.OUT)
        res[name] = bad
    return res


def exp_accuracy():
    ds = (5, 10, 25, 50, 100, 150, 200, 300, 390)
    return pmap(accuracy, [(t, d, 40) for t in (10, 20, 30, 40) for d in ds]) + \
        [dict(c={t: speed_of_sound(t) for t in (10, 20, 30, 40)})]


def exp_period():
    far = None
    s = [("three walls at 50 cm", dict.fromkeys(LABELS, 50.)), ("three walls at 150 cm", dict.fromkeys(LABELS, 150.)),
         ("three walls at 390 cm", dict.fromkeys(LABELS, 390.)),
         ("wall ahead at 150 cm, sides open", dict(left=far, center=150., right=far)), ("open space", dict.fromkeys(LABELS, far))]
    return pmap(period, [(n, d, 100) for n, d in s], 1)


def exp_walk(n=300):
    res = {}
    for kind in ("device", "stamped", "own"):
        for start in (200., 400.):
            for sides in (None, 100.):
                x = pmap(walk, [(kind, start, 100., sides, 1.0, 0, 0, s) for s in range(n)], 10)
                res[f"{kind}_{int(start)}_{'open' if sides is None else 'walls'}"] = summary(x)
    return res


def exp_stalls(n=60):
    res = {}
    for rate, ms in ((0, 0), (20, .1), (20, .3), (20, 1.), (20, 3.), (100, .1), (100, .3), (100, 1.), (100, 3.)):
        s = np.array(pmap(still, [("device", rate, ms, k, 25.) for k in range(n)], 2)).sum(0)
        w = summary(pmap(walk, [("device", 400., 100., None, 1.0, rate, ms, k) for k in range(2 * n)], 4))
        res[f"{rate}_{ms}"] = dict(cycles=int(s[0]), false_pct=100 * s[1] / s[0], off_pct=100 * s[2] / (3 * s[0]),
                                   lost_pct=100 * s[3] / (3 * s[0]), ttc=w["mean"], p5=w["p5"])
    return res


def exp_pole(n=80):
    res = {}
    for beam in (15., 30.):
        for off in range(0, 61, 5):
            z = pmap(pole, [("device", float(off), beam, 100., k) for k in range(n)], 4)
            t = [a for a, _ in z]
            res[f"{int(beam)}_{off}"] = dict(ttc=float(np.mean(t)), lo=float(min(t)), hi=float(max(t)),
                                             missed=sum(1 for a in t if a == 0), by=max(sorted({b for _, b in z}, key=str), key=[b for _, b in z].count))
    return res


if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    install(Board(VirtualClock()))
    for name in sys.argv[1:]:
        r = globals()["exp_" + name]()
        json.dump(r, open(os.path.join(OUT, name + ".json"), "w"), indent=1)
        print("==", name)
        for x in (r.items() if isinstance(r, dict) else enumerate(r)):
            print(x[0], {k: (round(v, 3) if isinstance(v, float) else v) for k, v in x[1].items()} if isinstance(x[1], dict) else x[1])
