"""Tests in real time: the real ModeManager, threads and drivers on the virtual board. Usage: realtime.py <switch|oled|deaf|mute>"""
import contextlib
import io
import json
import os
import sys
import threading
import time
import types

import numpy as np

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
os.environ["TRISENSE_TTS_CONSOLE"] = "1"
from hardware_emulation.board import Board, HCSR04, RealClock, install  # noqa: E402

OUT = os.path.join(ROOT, "hardware_emulation", "results")


class VirtualSSD1306:
    """Stands in for luma.oled: keeps the picture that the display driver sends and counts the bytes on the bus."""
    last = None

    def __init__(self, serial=None, width=128, height=64):
        self.size, self.frames, self.image = (width, height), 0, None
        self.bytes_per_frame = width * height // 8
        VirtualSSD1306.last = self

    def display(self, image):
        assert image.size == self.size and image.mode == "1"
        self.image, self.frames = image.copy(), self.frames + 1

    def clear(self):
        from PIL import Image
        self.display(Image.new("1", self.size, 0))


def install_display():
    mods = {n: types.ModuleType(n) for n in ("luma", "luma.core", "luma.core.interface", "luma.core.interface.serial",
                                             "luma.oled", "luma.oled.device")}
    mods["luma.core.interface.serial"].i2c = lambda port, address: (port, address)
    mods["luma.oled.device"].ssd1306 = VirtualSSD1306
    sys.modules.update(mods)


def wire(board, dist):
    from blind_mode.config import SENSORS
    for lb, trig, echo in SENSORS:
        board.attach(HCSR04(lb, lambda name, t: dist[name], noise_cm=0.3), trig, echo)


def switch(rounds=20):
    """Blind <-> Deaf <-> idle with obstacles close by, so the motors are running when the mode is left."""
    install_display()
    board = install(Board(RealClock()))
    from deaf_mode.audio_stream import PushAudioStreamer
    from shared.mode_manager import ModeManager
    wire(board, dict(left=40.0, center=25.0, right=None))
    m, left_on, threads = ModeManager(), 0, []
    for i in range(rounds):
        for mode in ("BLIND", "DEAF", "BLIND", "IDLE"):
            kw = dict(audio_source=PushAudioStreamer(), mock_display=False) if mode == "DEAF" else {}
            with contextlib.redirect_stdout(io.StringIO()):
                m.switch_mode(mode, **kw)
            if mode == "BLIND":
                time.sleep(0.35)
            else:
                state = {}
                for _, pin, s in board.log:
                    state[pin] = s
                left_on += sum(state.values())
                if mode == "DEAF":
                    assert m._pipelines["DEAF"].app.renderer.display.mode == "HardwareOLEDDisplay"
        threads.append(threading.active_count())
    with contextlib.redirect_stdout(io.StringIO()):
        m.shutdown()
    on, widths = {}, []
    for t, pin, s in board.log:
        if s:
            on[pin] = t
        elif pin in on:
            widths.append(1000 * (t - on.pop(pin)))
    w = np.array(widths)
    return dict(switches=4 * rounds, pulses=len(w), motors_left_on=left_on, errors=board.errors, threads=[threads[0], threads[-1]],
                full_300=[float(np.median(w[w > 295])), float(w.max())], full_150=float(np.median(w[(w > 145) & (w < 290)])),
                cut_short=int((w < 145).sum() + ((w > 175) & (w < 295)).sum()))


def oled():
    """Every caption of the clean speech test, drawn by the unmodified hardware display driver."""
    install_display()
    from PIL import Image, ImageDraw
    from deaf_mode.caption_formatter import CaptionFormatter
    from deaf_mode.oled_display import OLEDDisplay
    d = OLEDDisplay(use_mock=False)
    assert d.mode == "HardwareOLEDDisplay"
    font, f = d._driver.font, CaptionFormatter()
    caps = [x["hyp"] for x in json.load(open(os.path.join(ROOT, "ieee-paper/experiments/asr/clean_0.json")))]
    probe = ImageDraw.Draw(Image.new("1", (400, 64)))
    lines = [ln for c in caps for ln in f.format_caption(c, True)]
    right = [2 + probe.textbbox((0, 0), ln, font=font)[2] for ln in lines]
    bottom = 0
    worst = lines[int(np.argmax(right))]
    for c in caps:
        d.display_text_lines(f.get_display_lines(c, True), header="TriSense ASR [REC]")
        box = VirtualSSD1306.last.image.getbbox()
        bottom = max(bottom, box[3])
    d.display_text_lines(f.get_display_lines(caps[0], True), header="TriSense ASR [REC]")
    VirtualSSD1306.last.image.save(os.path.join(OUT, "oled_example.png"))
    bits = VirtualSSD1306.last.bytes_per_frame * 9
    return dict(captions=len(caps), lines=len(lines), cut=sum(r > 128 for r in right), widest_px=max(right), worst=worst, bottom_px=bottom,
                captions_cut=sum(any(2 + probe.textbbox((0, 0), ln, font=font)[2] > 128 for ln in f.format_caption(c, True)) for c in caps),
                header_px=2 + probe.textbbox((0, 0), "TriSense ASR [REC]", font=font)[2],
                frame_ms_100k=1000 * bits / 100e3, frame_ms_400k=1000 * bits / 400e3)


def deaf():
    """Time of each 250 ms block, for replay at slower processor speeds."""
    import wave
    from deaf_mode.asr_engine import ASREngine
    import emulator_server as E
    eng, t = ASREngine(use_mock=False), []
    w = wave.open(E.SAMPLE_WAV)
    a = w.readframes(w.getnframes())
    end = time.time() + 40
    while time.time() < end:
        eng.reset()
        for i in range(0, len(a), 8000):
            s = time.perf_counter()
            if eng.accept_waveform(a[i:i + 8000]):
                eng.get_result()
            else:
                eng.get_partial_result()
            t.append(1000 * (time.perf_counter() - s))
    return dict(audio_s=len(a) / 32000, block_ms=t)


def mute(videos=3, passes=3):
    """Cost of one camera frame with both landmark models together and with each alone."""
    import cv2
    from mute_mode.holistic import HolisticExtractor
    base = os.path.join(ROOT, "mute_mode", "raw_videos")
    ms = [x for x in json.load(open(os.path.join(base, "manifest.json"), encoding="utf-8")) if x["split"] == "test" and x["frame_end"] == -1][:videos]
    ex, ts, clips, runs = HolisticExtractor(), 0, [], []
    for x in ms:
        cap, frames = cv2.VideoCapture(os.path.join(base, x["path"])), []
        while True:
            ok, f = cap.read()
            if not ok:
                break
            frames.append(cv2.resize(f, (480, round(480 * f.shape[0] / f.shape[1]))))
        clips.append((frames, [ex._mp.Image(image_format=ex._mp.ImageFormat.SRGB, data=np.ascontiguousarray(f[:, :, ::-1])) for f in frames]))
    for _ in range(passes):                             # the speed of the laptop drifts, so every pass is kept
        t = dict(both=[], hands=[], pose=[])
        for frames, imgs in clips:
            for kind in t:
                for f, im in zip(frames, imgs):
                    ts += 40
                    s = time.perf_counter()
                    if kind == "both":
                        ex.extract(f, ts)
                    else:
                        getattr(ex, kind).detect_for_video(im, ts)
                        ex._last_ts = ts
                    t[kind].append(1000 * (time.perf_counter() - s))
        runs.append({k: float(np.median(v[5:])) for k, v in t.items()})
    return dict(frames=len(t["both"]), passes=runs, best={k: min(r[k] for r in runs) for k in runs[0]})


def budget():
    """Replay the measured times on a processor k times slower. Display time does not scale, since the bus sets it."""
    d, m, o = (json.load(open(os.path.join(OUT, n + ".json"))) for n in ("deaf", "mute", "oled"))
    n = -(-round(d["audio_s"] * 16000) // 4000)         # blocks in one pass over the recording
    b = np.array(d["block_ms"])
    b = np.median(b[:len(b) // n * n].reshape(-1, n), axis=0)   # one time delays of the laptop drop out
    asr = json.load(open(os.path.join(ROOT, "ieee-paper/experiments/asr/clean_0.json")))
    load = sum(x["t"] for x in asr) / sum(x["dur"] for x in asr)   # share of the speech time that recognition takes, 260 recordings
    b *= 250 * load / b.mean()                                  # shape of the short recording, mean cost of the 260
    r = dict(deaf={}, mute={}, load=load, limit={x: (250 - o["frame_ms_" + x]) / (250 * load) for x in ("100k", "400k")})
    for bus in ("100k", "400k"):
        for k in (1, 1.5, 2, 2.5, 2.9, 3.1, 3.5, 4, 4.5, 5, 6):
            done, waiting, delay, lost = 0.0, [], [], 0
            for i in range(2400):                       # ten minutes of speech
                now = 250.0 * i
                waiting = [x for x in waiting if x > now]
                if len(waiting) >= 64:                  # the queue of Deaf Mode is full
                    lost += 1
                    continue
                start = max(done, now)
                done = start + k * b[i % len(b)] + o["frame_ms_" + bus]
                waiting.append(done)
                delay.append(done - now)
            r["deaf"][f"{bus}_{k}"] = dict(median=float(np.median(delay)), p95=float(np.percentile(delay, 95)), end=float(np.mean(delay[-100:])), lost=lost)
    for k in (1, 2, 3, 4, 5, 6, 8, 10):
        both, hands = m["best"]["both"], m["best"]["hands"]
        r["mute"][k] = dict(every=1000 / (k * both), third=1000 / (k * (both + 2 * hands) / 3))
    r["mute_limit_5fps"] = dict(every=200 / both, third=200 / ((both + 2 * hands) / 3))
    return r


if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    for name in sys.argv[1:]:
        r = globals()[name]()
        json.dump(r, open(os.path.join(OUT, name + ".json"), "w"), indent=1)
        print("==", name, {k: v for k, v in r.items() if k != "block_ms"}, flush=True)
        if "block_ms" in r:
            print(len(r["block_ms"]), np.percentile(r["block_ms"], [50, 95, 99]), max(r["block_ms"]))
