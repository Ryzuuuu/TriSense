"""
Virtual Raspberry Pi 4 for TriSense.

The mock in blind_mode/ only returns convenient values. This board behaves like
the parts on the wiring list, so the unmodified drivers can be tested against
the rules and the timing of the real ones:

  * GPIO follows RPi.GPIO: a pin must be configured before it is used, a pin
    cannot be driven after cleanup(), and inputs cannot be written.
  * Every pin that carries I2C or I2S on the TriSense header is reserved, so a
    driver that claims it is reported as a wiring conflict.
  * HC-SR04 sensors follow the data sheet: a trigger of at least 10 us, a burst
    of eight cycles at 40 kHz, an echo as long as the flight of the sound at the
    given air temperature, and a 38 ms echo when nothing reflects the burst.
  * Time is either virtual (repeatable, faster than real time, every GPIO read
    costs time and the operating system can interrupt the program) or real.

It is an emulation. It says nothing about parts that do not follow their data
sheet, and nothing about how fast a Raspberry Pi runs the models.
"""
import math
import random
import threading
import time as _time

BUS_PINS = {2: "I2C data (display)", 3: "I2C clock (display)", 18: "I2S bit clock",
            19: "I2S word select", 20: "I2S microphone data", 21: "I2S amplifier data"}
BURST_S = 8 / 40000.0        # eight cycles at 40 kHz
NO_ECHO_S = 0.038            # echo length when nothing reflects the burst
MIN_TRIGGER_S = 10e-6


class WiringError(RuntimeError):
    pass


def speed_of_sound(temp_c):
    """Speed of sound in dry air, cm/s."""
    return 33130.0 * math.sqrt(1.0 + temp_c / 273.15)


class VirtualClock:
    """Replaces the time module inside the drivers. Calls cost time, stalls model a busy processor."""

    def __init__(self, call_s=5e-6, stall_rate=0.0, stall_mean_s=0.0, rng=None):
        self.t = 0.0
        self.call_s, self.stall_rate, self.stall_mean_s = call_s, stall_rate, stall_mean_s
        self.rng = rng or random.Random(0)
        self._next = self._draw() if stall_rate else math.inf

    def _draw(self):
        return self.t + self.rng.expovariate(self.stall_rate)

    def advance(self, dt):
        self.t += dt
        while self.t >= self._next:
            self.t += self.rng.expovariate(1.0 / self.stall_mean_s)
            self._next = self._draw()

    def perf_counter(self):
        return self.t

    monotonic = time = perf_counter

    def sleep(self, s):
        self.advance(max(0.0, s))


class RealClock:
    call_s = 0.0
    perf_counter = staticmethod(_time.perf_counter)
    monotonic = staticmethod(_time.monotonic)
    time = staticmethod(_time.time)
    sleep = staticmethod(_time.sleep)

    def advance(self, dt):
        pass


class HCSR04:
    """scene(label, t) returns the distance in cm to the nearest reflector in the beam, or None."""

    def __init__(self, label, scene, temp_c=20.0, noise_cm=0.0, rng=None):
        self.label, self.scene, self.temp_c, self.noise_cm = label, scene, temp_c, noise_cm
        self.rng = rng or random.Random(0)
        self.rise = self.fall = self._armed = None
        self.short_triggers = self.ignored_triggers = 0

    def trigger(self, state, t):
        if state:
            self._armed = t
            return
        if self._armed is None:
            return
        width, self._armed = t - self._armed, None
        if width < MIN_TRIGGER_S * 0.999:
            self.short_triggers += 1
            return
        if self.fall is not None and t < self.fall:      # still busy with the last measurement
            self.ignored_triggers += 1
            return
        d = self.scene(self.label, t)
        self.rise = t + BURST_S
        if d is None or not 2.0 <= d <= 400.0:
            self.fall = self.rise + NO_ECHO_S
        else:
            d = max(2.0, d + (self.rng.gauss(0, self.noise_cm) if self.noise_cm else 0.0))
            self.fall = self.rise + 2.0 * d / speed_of_sound(self.temp_c)

    def next_edge(self, t):
        """Time until the echo line changes again, or infinity."""
        return min((e - t for e in (self.rise, self.fall) if e is not None and e > t), default=math.inf)

    def level(self, t):
        return 1 if self.rise is not None and self.rise <= t < self.fall else 0


class Board:
    """Drop in replacement for the RPi.GPIO module."""
    BCM, BOARD, OUT, IN, LOW, HIGH = 11, 10, 0, 1, 0, 1
    PUD_OFF, PUD_DOWN, PUD_UP, FALLING, RISING = 20, 21, 22, 32, 31

    def __init__(self, clock=None, strict_pins=True):
        self.clock = clock or RealClock()
        self.strict_pins = strict_pins
        self._mode, self._dir, self._level = None, {}, {}
        self._lock = threading.RLock()
        self.sensors_by_trig, self.sensors_by_echo = {}, {}
        self.log, self.errors = [], []

    def attach(self, sensor, trig, echo):
        self.sensors_by_trig[trig] = self.sensors_by_echo[echo] = sensor

    def _fail(self, msg, exc=RuntimeError):
        self.errors.append(msg)
        raise exc(msg)

    def setwarnings(self, flag):
        pass

    def setmode(self, mode):
        self._mode = mode

    def setup(self, pin, direction, pull_up_down=20, initial=None):
        with self._lock:
            if self._mode is None:
                self._fail("Please set pin numbering mode using GPIO.setmode()")
            if self.strict_pins and pin in BUS_PINS:
                self._fail(f"GPIO{pin} already carries {BUS_PINS[pin]}", WiringError)
            self._dir[pin] = direction
            self._level[pin] = initial or 0

    def output(self, pin, state):
        with self._lock:
            if self._dir.get(pin) != self.OUT:
                self._fail(f"GPIO{pin} is driven but not set up as an output")
            state = 1 if state else 0
            self.clock.advance(self.clock.call_s)
            t = self.clock.perf_counter()
            if self._level[pin] != state:
                self._level[pin] = state
                if pin in self.sensors_by_trig:
                    self.sensors_by_trig[pin].trigger(state, t)
                else:
                    self.log.append((t, pin, state))

    def input(self, pin):
        with self._lock:
            if pin not in self._dir:
                self._fail(f"GPIO{pin} is read but not set up")
            s = self.sensors_by_echo.get(pin)
            c = self.clock.call_s
            if s and c:   # polling loop: skip identical reads, but stop well before the next edge
                c *= max(1, int(min(s.next_edge(self.clock.t) - 4 * c, 200e-6) / c))
            self.clock.advance(c)
            return s.level(self.clock.perf_counter()) if s else self._level[pin]

    def cleanup(self, *_):
        with self._lock:
            self._dir.clear()
            self._level.clear()
            self._mode = None

    def pins_high(self):
        with self._lock:
            return [p for p, v in self._level.items() if v and self._dir.get(p) == self.OUT]


def install(board):
    """Make 'import RPi.GPIO' return this board in every driver, and give them its clock."""
    import os
    import sys
    import types
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    for p in (root, os.path.join(root, "blind_mode")):
        if p not in sys.path:
            sys.path.insert(0, p)
    pkg = types.ModuleType("RPi")
    pkg.GPIO = board
    sys.modules["RPi"], sys.modules["RPi.GPIO"] = pkg, board
    for m in ("gpio_setup", "distance", "haptic"):
        for name in (m, f"blind_mode.{m}"):
            mod = sys.modules.get(name)
            if mod:
                mod.GPIO = board
    import distance
    distance.GPIO = board
    if isinstance(board.clock, VirtualClock):
        distance.time = board.clock
    return board
