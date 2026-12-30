#!/usr/bin/env python3
"""Listens to every ISS frequency an RTL-SDR can hear during a pass (tracker mode "all").

    iss_monitor.py SETTINGS.json          (the tracker writes the settings and starts this)

The dongle takes in a 960 kHz wide slice at a time, so all the channels in one band are heard
together. It sits on the 70 cm band, where the ISS repeater and packet radio are, and looks at
the 2 m channels every minute or so; when something is transmitting it stays until that ends.
Doppler is corrected in software, so nothing is lost to retuning.

In the pass folder it leaves one recording per transmission (recording_<MHz>_<nn>.wav) and
levels.csv, the strength of every channel each second. Each line on stdout is a JSON event for
the tracker: "tuned", "packet", "signal" (one has started) or "signal_end"."""
import csv, json, os, select, signal, subprocess, sys, threading, time, wave

import numpy as np

from waterfall_tap import Waterfall, OUT as WATERFALL_OUT, BINS

RATE = 960_000                 # what the dongle delivers
AUDIO = 48_000                 # per channel, before recording
DECIM = RATE // AUDIO
M = 2048                       # samples per channel in one FFT block ...
OVERLAP = 512                  # ... of which this many repeat the previous block
N, SKIP = M * DECIM, OVERLAP * DECIM
HOP = N - SKIP                 # 32 ms of new signal per block
HOP_S = HOP / RATE
BIN_HZ = RATE / N
SETTLE_S = 0.3                 # thrown away after tuning
STALL_S = 5                    # no samples for this long = the dongle is gone

OPEN_DB, OPEN_HOPS = 2.5, 4    # louder than the noise by this much for 0.13 s = a transmission
CLOSE_DB = 1.5
PRE_ROLL_S = 0.5

# centre: away from every channel, because the dongle always has a false signal exactly there.
# dwell: seconds before looking elsewhere; hold: how long to wait for more after a transmission.
BANDS = {
    "70cm": {"centre": 437.680, "view": 437.690, "dwell": 40, "hold": 10,
             "channels": {437.800: "voice", 437.825: "packet", 437.550: "sstv"}},
    "2m": {"centre": 145.700, "view": 145.810, "dwell": 8, "hold": 45,
           "channels": {145.800: "voice", 145.825: "packet"}},
    "service": {"centre": 143.500, "view": 143.625, "dwell": 5, "hold": 20,
                "channels": {143.625: "voice"}},
}
ORDER = ["70cm", "2m", "70cm", "service"]

out_lock = threading.Lock()


def emit(**event):
    with out_lock:
        print(json.dumps(event), flush=True)


def lowpass(width, cutoff, rate):
    n = np.arange(width) - (width - 1) / 2
    h = np.sinc(2 * cutoff / rate * n) * np.hamming(width)
    return h / h.sum()


class PacketDecoder:
    """One direwolf per packet channel. It gets all the audio, not just what looks like a signal."""

    def __init__(self, mhz, conf):
        self.mhz = mhz
        # its own session: it must outlive the SIGINT that ends a pass to finish the last packet
        self.proc = subprocess.Popen(["direwolf", "-c", conf, "-r", str(AUDIO), "-t", "0", "-q", "hd", "-"],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
        self.thread = threading.Thread(target=self.read, daemon=True)
        self.thread.start()

    def read(self):
        for line in self.proc.stdout:
            line = line.decode("utf-8", "replace").strip()
            if line.startswith("["):
                emit(event="packet", mhz=self.mhz, line=line)

    def feed(self, pcm):
        try:
            self.proc.stdin.write(pcm)
            self.proc.stdin.flush()
        except (BrokenPipeError, ValueError):
            pass

    def close(self):
        try:
            self.proc.stdin.close()
        except BrokenPipeError:
            pass
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.thread.join(timeout=1)


def channel_filter(full, stop):
    """Lets +/-full Hz through, nothing beyond +/-stop Hz."""
    x = np.clip((stop - np.abs(Channel.offsets * BIN_HZ)) / (stop - full), 0, 1)
    return np.sin(x * np.pi / 2) ** 2


class Channel:
    offsets = np.arange(-M // 2, M // 2)
    audio_fir = lowpass(97, 4_500, AUDIO)

    def __init__(self, mhz, kind, band, outdir, decoder):
        self.mhz, self.kind, self.outdir, self.decoder = mhz, kind, outdir, decoder
        # packets are narrower than voice, and a narrow filter digs out weaker ones
        self.shape = channel_filter(6_000, 8_500) if kind == "packet" else channel_filter(8_000, 11_000)
        self.base_hz = (mhz - band["centre"]) * 1e6
        self.others = [(o - mhz) * 1e6 for o in band["channels"] if o != mhz]
        # noise is measured next to the channel, clear of the other channels
        near = np.arange(-int(90e3 / BIN_HZ), int(90e3 / BIN_HZ))
        hz = near * BIN_HZ
        clear = np.abs(hz) > 14e3
        for o in self.others:
            clear &= np.abs(hz - o) > 14e3
        self.noise_bins = near[clear]
        self.sum_db, self.sum_n = 0.0, 0
        self.count = 0
        self.reset()

    def reset(self):
        """Called when the band is tuned: nothing carries over from the last visit."""
        self.theta = 0.0
        self.last = np.complex64(1)
        self.hist = np.zeros(len(self.audio_fir) - 1)
        self.recent = []
        self.pre = []
        self.dc = 0.0
        self.sig = None

    def block(self, spectrum, power, doppler_hz, now, elapsed):
        """One 32 ms block. Returns True while a transmission is being received."""
        k = int(round((self.base_hz + doppler_hz) / BIN_HZ))
        x = np.fft.ifft(np.fft.ifftshift(spectrum[(k + self.offsets) % N] * self.shape))[OVERLAP:]
        # keep the phase continuous from block to block, also when k follows the Doppler shift
        x = x * np.exp(-1j * (self.theta - 2 * np.pi * k * SKIP / N))
        self.theta = (self.theta + 2 * np.pi * k * HOP / N) % (2 * np.pi)
        hz = np.angle(x * np.conj(np.concatenate(([self.last], x[:-1])))) / np.pi * (AUDIO / 2)
        self.last = x[-1]

        if self.decoder:
            self.decoder.feed(np.clip(hz / 24_000 * 16_384, -32768, 32767).astype("<i2").tobytes())

        near = power[(k + self.offsets[M // 2 - 341:M // 2 + 341]) % N]      # +/-8 kHz
        noise = np.median(power[(k + self.noise_bins) % N]) / np.log(2)
        core = near[85:-85]                                                  # +/-6 kHz
        self.recent = (self.recent + [core.mean() / max(noise, 1e-12)])[-OPEN_HOPS:]
        db = 10 * np.log10(max(np.mean(self.recent), 1e-3))
        self.sum_db, self.sum_n = self.sum_db + db, self.sum_n + 1

        # audio for the recording: low-passed, half the rate, loud enough to hear
        self.dc += (hz.mean() - self.dc) * 0.05
        y = np.concatenate((self.hist, hz))
        self.hist = y[-len(self.hist):]
        y = np.convolve(y, self.audio_fir, "valid")[::2] - self.dc
        pcm = np.clip(y / 8_000 * 28_000, -32768, 32767).astype("<i2").tobytes()

        if self.sig is None:
            self.pre = (self.pre + [pcm])[-int(PRE_ROLL_S / HOP_S):]
            if len(self.recent) == OPEN_HOPS and db >= OPEN_DB:
                self.start(now, elapsed)
        else:
            self.sig["wav"].writeframes(pcm)
            above = near - noise
            total = above.sum()
            if db >= CLOSE_DB:
                self.sig["last"] = elapsed
                self.sig["last_time"] = now
                self.sig["peak"] = max(self.sig["peak"], db)
                if total > 0:
                    offs = np.arange(-341, 341) * BIN_HZ
                    self.sig["track"].append((elapsed, doppler_hz, float((offs * above).sum() / total)))
            elif elapsed - self.sig["last"] > (1.0 if self.kind == "packet" else 3.0):
                self.end()
        return self.sig is not None

    def start(self, now, elapsed):
        while True:                                  # keep numbering after a receiver restart
            self.count += 1
            name = f"recording_{self.mhz:.3f}MHz_{self.count:02d}.wav"
            path = os.path.join(self.outdir, name)
            if not os.path.exists(path):
                break
        w = wave.open(path, "wb")
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(AUDIO // 2)
        for pcm in self.pre:
            w.writeframes(pcm)
        self.pre = []
        self.sig = {"wav": w, "file": name, "from": now, "first": elapsed, "last": elapsed,
                    "last_time": now, "peak": 0.0, "track": []}
        emit(event="signal", mhz=self.mhz, kind=self.kind, time=now, file=name)

    def origin(self):
        """The ISS drifts by the predicted Doppler, which has been taken out, so its signal stays
        put here. Something on the ground doesn't drift, so here it moves the opposite way."""
        t = np.array(self.sig["track"])
        if len(t) < 10 or np.ptp(t[:, 1]) < 600:
            return "unknown"                         # too short to tell
        slope = np.polyfit(t[:, 1], t[:, 2], 1)[0]
        return "iss" if slope > -0.4 else "local" if slope < -0.6 else "unknown"

    def end(self):
        s = self.sig
        s["wav"].close()
        off = float(np.median([x[2] for x in s["track"]])) if s["track"] else 0.0
        emit(event="signal_end", mhz=self.mhz, kind=self.kind, time=s["from"],
             seconds=round(max(HOP_S, s["last_time"] - s["from"]), 1), peak_db=round(float(s["peak"]), 1),
             offset_hz=round(off), origin=self.origin(), file=s["file"])
        self.sig = None

    def level(self):
        db = self.sum_db / self.sum_n if self.sum_n else None
        self.sum_db, self.sum_n = 0.0, 0
        return db


class Monitor:
    def __init__(self, cfg):
        self.cfg = cfg
        self.dir = cfg["outdir"]
        table = np.array(cfg["doppler"])             # [[unix time, shift as a fraction], ...]
        self.dop_t, self.dop = table[:, 0], table[:, 1]
        self.sim_time = cfg.get("sim_start")         # tests only: time comes from the samples
        self.stopping = False
        self.decoders = {}
        self.channels = {}
        for name, band in BANDS.items():
            self.channels[name] = []
            for mhz, kind in band["channels"].items():
                if kind == "packet":
                    self.decoders[mhz] = PacketDecoder(mhz, cfg["direwolf_conf"])
                self.channels[name].append(Channel(mhz, kind, band, self.dir, self.decoders.get(mhz)))
        path = os.path.join(self.dir, "levels.csv")
        new = not os.path.exists(path)
        self.levels = open(path, "a", newline="")
        self.level_csv = csv.writer(self.levels)
        if new:
            self.level_csv.writerow(["utc_time", "frequency_mhz", "db_above_noise"])
        self.window = np.hanning(640).astype(np.float32)
        self.proc = None

    def radio(self, centre):
        c = self.cfg
        cmd = c.get("radio_cmd") or ["rtl_sdr", "-d", str(c["device"]), "-g", str(c["gain"])]
        self.proc = subprocess.Popen(cmd + ["-f", str(int(round(centre * 1e6))), "-s", str(RATE), "-"],
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def radio_off(self):
        if self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
            self.proc.stdout.close()
            self.proc = None

    def read(self, count):
        """count bytes from the dongle, or None when it's gone or we're stopping."""
        parts, fd = [], self.proc.stdout.fileno()
        while count:
            if self.stopping or not select.select([fd], [], [], STALL_S)[0]:
                return None
            data = os.read(fd, min(count, 1 << 20))
            if not data:
                return None
            parts.append(data)
            count -= len(data)
        return b"".join(parts)

    def waterfall_rows(self, fall, iq, shift):
        """The part of the band around the channels, moved to the middle: 256 bins of 1.5 kHz."""
        n = len(iq) // 640 * 640
        p = (np.abs(np.fft.fft(iq[:n].reshape(-1, 640) * self.window, axis=1)) ** 2).mean(axis=0)
        fall.add_power(np.roll(np.fft.fftshift(p), -shift)[320 - BINS // 2:320 + BINS // 2])

    def visit(self, name):
        """Listen to one band until its time is up. False when the radio stopped."""
        band, chans = BANDS[name], self.channels[name]
        self.radio(band["centre"])
        emit(event="tuned", band=name, mhz=[c.mhz for c in chans])
        for c in chans:
            c.reset()
        if self.read(int(SETTLE_S * RATE) * 2) is None:
            return False
        fall = None
        if self.cfg.get("waterfall", True):
            fall = Waterfall(int(BINS * RATE / 640), int(band["view"] * 1e6), self.cfg.get("waterfall_out", WATERFALL_OUT))
        shift = int(round((band["view"] - band["centre"]) * 1e6 / (RATE / 640)))
        old = np.zeros(SKIP, np.complex64)
        elapsed, busy_until, level_at, rows = 0.0, 0.0, 1.0, []
        while True:
            raw = self.read(HOP * 2)
            if raw is None:
                return False
            s = np.frombuffer(raw, np.uint8).astype(np.float32) - 127.4
            iq = s[0::2] + 1j * s[1::2]
            elapsed += HOP_S
            if self.sim_time is None:
                now = time.time()
            else:
                self.sim_time += HOP_S
                now = self.sim_time
            spectrum = np.fft.fft(np.concatenate((old, iq)).astype(np.complex64))
            old = iq[-SKIP:]
            power = spectrum.real ** 2 + spectrum.imag ** 2
            fraction = float(np.interp(now, self.dop_t, self.dop))
            for c in chans:
                receiving = c.block(spectrum, power, c.mhz * 1e6 * fraction, now, elapsed)
                if receiving and c.origin() != "local":
                    busy_until = elapsed + band["hold"]
            if fall:
                rows.append(iq)
                if len(rows) * HOP_S >= 0.19:
                    try:
                        self.waterfall_rows(fall, np.concatenate(rows), shift)
                    except Exception as e:           # the recordings matter more
                        print(f"waterfall off: {e}", file=sys.stderr, flush=True)
                        fall = None
                    rows = []
            if elapsed >= level_at:
                level_at += 1
                stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
                self.level_csv.writerows([stamp, c.mhz, f"{c.level():.2f}"] for c in chans)
                self.levels.flush()
            if elapsed >= band["dwell"] and elapsed >= busy_until:
                return True

    def run(self):
        ok = True
        try:
            while ok and not self.stopping:
                for name in ORDER:
                    ok = self.visit(name)
                    for c in self.channels[name]:
                        if c.sig:
                            c.end()
                    self.radio_off()
                    if not ok or self.stopping:
                        break
        finally:
            self.radio_off()
            for d in self.decoders.values():
                d.close()
            self.levels.close()
        return 0 if self.stopping else 1             # 1: the tracker starts us again


def main():
    with open(sys.argv[1]) as f:
        monitor = Monitor(json.load(f))

    def stop(*_):
        monitor.stopping = True

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    sys.exit(monitor.run())


if __name__ == "__main__":
    main()
