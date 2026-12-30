#!/usr/bin/env python3
"""Sits between rtl_fm and the recorder during a pass:

    rtl_fm -M raw ...  |  waterfall_tap.py --rate 24000 --freq 145825000  |  sox / direwolf

rtl_fm sends raw I/Q samples. This removes rtl_fm's false centre signal, turns them into FM
audio (on stdout), and on the way writes a live spectrum to /dev/shm/iss_waterfall.json, which the
ISS web page draws as a waterfall. The audio always comes first: if the waterfall part
fails, it's switched off and the audio carries on."""
import argparse, base64, json, os, signal, sys, time

import numpy as np

OUT = "/dev/shm/iss_waterfall.json"    # RAM, not the SD card
BINS = 256
ROWS_PER_S = 5
KEEP_ROWS = 50                         # the page polls faster than this fills (10 s)
DB_BELOW, DB_RANGE = 3.0, 33.0         # colour scale: noise floor - 3 dB ... + 30 dB


class Waterfall:
    def __init__(self, rate, freq, out):
        self.rate, self.freq, self.out = rate, freq, out
        self.id = int(time.time() * 1000)          # changes at every retune
        self.need = rate // ROWS_PER_S
        self.win = np.hanning(BINS).astype(np.float32)
        self.buf = np.zeros(0, np.complex64)
        self.floor = None
        self.seq = 0
        self.rows = []

    def add(self, iq):
        self.buf = np.concatenate((self.buf, iq))
        new = False
        while len(self.buf) >= self.need:
            self.row(self.buf[:self.need])
            self.buf = self.buf[self.need:]
            new = True
        if new:
            self.write()

    def row(self, x):
        x = x[:len(x) // BINS * BINS].reshape(-1, BINS) * self.win
        power = (np.abs(np.fft.fft(x, axis=1)) ** 2).mean(axis=0)
        self.add_row(np.fft.fftshift(power))

    def add_power(self, power):
        """A finished row of BINS powers, lowest frequency first (used by iss_monitor.py)."""
        self.add_row(power)
        self.write()

    def add_row(self, power):
        db = 10 * np.log10(power + 1e-3)
        # 30th percentile = noise, even when a strong signal fills half the width
        level = float(np.percentile(db, 30))
        self.floor = level if self.floor is None else 0.95 * self.floor + 0.05 * level
        v = np.clip((db - self.floor + DB_BELOW) / DB_RANGE, 0, 1) * 255
        self.rows.append(base64.b64encode(v.astype(np.uint8).tobytes()).decode())
        self.rows = self.rows[-KEEP_ROWS:]
        self.seq += 1

    def write(self):
        tmp = self.out + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"id": self.id, "seq": self.seq, "freq_hz": self.freq, "span_hz": self.rate,
                       "bins": BINS, "rows_per_s": ROWS_PER_S, "rows": self.rows}, f)
        os.replace(tmp, self.out)


class CentreLine:
    """Removes the false signal rtl_fm puts exactly on the tuned frequency. Its rounding leaves every
    sample half a step off, which adds up to a steady carrier about 10 dB above the noise at 48k;
    the FM demodulator then follows that instead of a weak ISS signal. The offset is constant, so a
    slow average (10 s) finds it without touching packets, which last under a second."""

    def __init__(self, rate):
        self.span, self.seen, self.offset = rate * 10, 0, 0j

    def __call__(self, iq):
        self.seen = min(self.seen + len(iq), self.span)
        self.offset += (complex(iq.mean()) - self.offset) * min(1.0, len(iq) / self.seen)
        return (iq - self.offset).astype(np.complex64)


class FmDemod:
    """Same maths as rtl_fm's -M fm, with its -E dc or -E deemp."""

    def __init__(self, rate, dc, deemp, double):
        self.last = np.complex64(0)
        self.dc, self.dc_avg = dc, 0.0
        self.double, self.prev_out = double, 0.0
        self.fir = None
        if deemp:                                  # 75 us one-pole filter, written out as a FIR
            a = round(1 / (1 - np.exp(-1 / (rate * 75e-6))))
            self.fir = (1 / a) * (1 - 1 / a) ** np.arange(64)
            self.hist = np.zeros(63)

    def __call__(self, iq):
        prev = np.concatenate(([self.last], iq[:-1]))
        self.last = iq[-1]
        y = np.angle(iq * np.conj(prev)) / np.pi * 16384
        if self.fir is not None:
            y = np.concatenate((self.hist, y))
            self.hist = y[-63:]
            y = np.convolve(y, self.fir, "valid")
        if self.dc:
            self.dc_avg = (y.mean() + self.dc_avg * 9) / 10
            y = y - self.dc_avg
        if self.double:                            # 24k -> 48k
            up = np.empty(len(y) * 2)
            up[1::2] = y
            up[0::2] = (np.concatenate(([self.prev_out], y[:-1])) + y) / 2
            self.prev_out = y[-1]
            y = up
        return np.clip(y, -32768, 32767).astype("<i2").tobytes()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rate", type=int, required=True, help="I/Q samples per second")
    ap.add_argument("--freq", type=int, required=True, help="tuned frequency in Hz (for the labels)")
    ap.add_argument("--dc", action="store_true", help="remove DC, like rtl_fm -E dc")
    ap.add_argument("--deemp", action="store_true", help="de-emphasis, like rtl_fm -E deemp")
    ap.add_argument("--double", action="store_true", help="output audio at twice the I/Q rate")
    ap.add_argument("--out", default=OUT)
    a = ap.parse_args()
    # The tracker stops the whole pipeline with SIGINT; keep going until rtl_fm closes the pipe.
    signal.signal(signal.SIGINT, signal.SIG_IGN)

    clean = CentreLine(a.rate)
    demod = FmDemod(a.rate, a.dc, a.deemp, a.double)
    fall = Waterfall(a.rate, a.freq, a.out)
    left = b""
    while True:
        data = os.read(0, 65536)
        if not data:
            break
        data = left + data
        n = len(data) // 4 * 4
        left = data[n:]
        if not n:
            continue
        s = np.frombuffer(data[:n], "<i2").astype(np.float32)
        iq = clean((s[0::2] + 1j * s[1::2]).astype(np.complex64))
        try:
            sys.stdout.buffer.write(demod(iq))
            sys.stdout.buffer.flush()
        except BrokenPipeError:
            os._exit(0)
        if fall:
            try:
                fall.add(iq)
            except Exception as e:
                print(f"waterfall off: {e}", file=sys.stderr, flush=True)
                fall = None


if __name__ == "__main__":
    main()
