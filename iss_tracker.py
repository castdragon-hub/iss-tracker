#!/usr/bin/env python3
"""
ISS pass tracker + logger for the Ward Drive rig (Raspberry Pi 5 + RTL-SDR).

What it does:
  * Predicts ISS passes over your location, offline, from cached orbit data (TLE).
  * Refreshes the TLE from CelesTrak whenever the Pi is online (keeps the old one if not).
  * A few minutes before a pass: beeps and marks the status as "alert".
  * When the ISS rises: frees the RTL-SDR (optional hook), tunes it automatically
    and, depending on the mode, plays / records / decodes what it hears:
        aprs_*  -> 145.825 / 437.825 MHz, decodes APRS packets with Direwolf (with Doppler
                   correction), logs them to CSV
        sstv    -> 145.800 MHz, records the pass and decodes slow-scan pictures afterwards
        voice   -> 145.800 MHz, plays the audio (and records it)
  * When the ISS sets: stops, hands the RTL-SDR back, and bundles the pass into
    passes/<UTC time>.zip  (packet log, pictures, recording, summary).
  * Between passes: logs aircraft from readsb (ADS-B, 1090 MHz).
  * Writes a live status file (JSON) that the Ward Drive screen can read, and advertises
    the same status over Bluetooth LE as "WD-ISS" for Crow hubs (github.com/castdragon-hub/the-murder).

See README.md for setup.

Needs on the Pi:
  sudo apt install rtl-sdr alsa-utils sox direwolf python3-pip
  pip install skyfield sstv --break-system-packages
"""

import base64
import csv
import glob
import hashlib
import hmac
import json
import math
import os
import re
import shutil
import signal
import smtplib
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import wave
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

from skyfield.api import EarthSatellite, load, wgs84

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
TLE_PATH = os.path.join(HERE, "iss.tle")
BEEP_PATH = os.path.join(HERE, "beep.wav")
DIREWOLF_CONF = os.path.join(HERE, "direwolf-sdr.conf")
WATERFALL_TAP = os.path.join(HERE, "waterfall_tap.py")
MONITOR = os.path.join(HERE, "iss_monitor.py")
MONITOR_SETTINGS = "/tmp/iss_monitor.json"
MONITOR_DIREWOLF = "/tmp/iss_monitor_direwolf.conf"
ISS_NORAD_ID = 25544
TLE_URL = f"https://celestrak.org/NORAD/elements/gp.php?CATNR={ISS_NORAD_ID}&FORMAT=tle"

# Each mode lists the frequencies it uses. aprs_both listens to the first for the first half
# of the pass and the second for the rest (one RTL-SDR can only sit on one of them at a time).
MODE_FREQS = {
    # every ISS channel this kind of dongle can hear, several at once (see iss_monitor.py)
    "all": [437.800, 437.825, 437.550, 145.800, 145.825, 143.625],
    "aprs_uhf": [437.825],            # ISS APRS while the VHF radio is out of service
    "aprs_vhf": [145.825],            # ISS APRS normal frequency
    "aprs_both": [437.825, 145.825],
    "aprs_auto": None,                # looks up which APRS frequency is active before each pass
    "sstv": [145.800],
    "voice": [145.800],
}
ISS_CALLS = ("RS0ISS", "ARISS", "NA1SS")   # names the ISS digipeater shows up as

APRS_FREQ_CACHE = os.path.join(HERE, "aprs_freqs.json")
APRS_FALLBACK = [437.825, 145.825]
SATNOGS_URL = (f"https://db.satnogs.org/api/transmitters/"
               f"?satellite__norad_cat_id={ISS_NORAD_ID}&format=json")

# Run as a separate process: python -c SSTV_CODE recording.wav output-name
SSTV_CODE = """
import sys, sstv
for i, image in enumerate(sstv.decode_from_wav(sys.argv[1]), 1):
    image.save(f"{sys.argv[2]}_{i}.png")
"""

# Direwolf prints received packets like:  [0.4] W1ABC-7>APRS,RS0ISS*,WIDE2-1:=3555.34N/08000.32W...
PACKET_RE = re.compile(r"^\[[^\]]*\]\s+([A-Z0-9-]+)>([^:]+):(.*)$")

ts = load.timescale()


# ---------------------------------------------------------------- helpers

def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def utcnow():
    return datetime.now(timezone.utc)


def load_config():
    if not os.path.exists(CONFIG_PATH):
        example = os.path.join(HERE, "config.example.json")
        if os.path.exists(example):
            shutil.copy(example, CONFIG_PATH)
            os.chmod(CONFIG_PATH, 0o600)      # it can hold an API key and an email app password
            sys.exit(f"Created {CONFIG_PATH} from config.example.json. "
                     "Set your latitude and longitude in it, then start again.")
        sys.exit(f"{CONFIG_PATH} not found (copy config.example.json to config.json).")
    with open(CONFIG_PATH) as f:
        return json.load(f)


def write_status(cfg, data):
    """Atomic write so the screen never reads a half-written file."""
    path = cfg["status_file"]
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def make_beep():
    """Create a short two-tone beep WAV once, so no extra sound files are needed."""
    if os.path.exists(BEEP_PATH):
        return
    rate = 22050
    frames = bytearray()
    for freq, dur in ((880, 0.25), (0, 0.1), (1320, 0.35)):
        for i in range(int(rate * dur)):
            v = int(12000 * math.sin(2 * math.pi * freq * i / rate)) if freq else 0
            frames += struct.pack("<h", v)
    with wave.open(BEEP_PATH, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))


def make_direwolf_conf():
    """Direwolf settings for reading audio from rtl_fm (receive only, nothing transmits)."""
    if not os.path.exists(DIREWOLF_CONF):
        with open(DIREWOLF_CONF, "w") as f:
            f.write("ADEVICE null null\nCHANNEL 0\nMODEM 1200\n")


def beep(cfg, times=3):
    if not cfg.get("beeps", True):
        return
    for _ in range(times):
        subprocess.run(["aplay", "-q", BEEP_PATH], check=False)
        time.sleep(0.3)


def run_hook(cmd, label):
    if cmd:
        log(f"{label}: {cmd}")
        subprocess.run(cmd, shell=True, check=False)


# ---------------------------------------------------------------- orbit data

def tle_age_hours():
    if not os.path.exists(TLE_PATH):
        return None
    return (time.time() - os.path.getmtime(TLE_PATH)) / 3600


def read_tle():
    """The saved orbit data as (name, line 1, line 2), or None if it's missing or damaged."""
    try:
        with open(TLE_PATH) as f:
            lines = [l.strip() for l in f.readlines()[:3]]
    except (OSError, ValueError):
        return None
    if len(lines) == 3 and lines[1].startswith("1 ") and lines[2].startswith("2 "):
        return lines
    return None


def refresh_tle(max_age_hours):
    """Download fresh orbit data if ours is old or damaged. Keep the old copy if offline."""
    age = tle_age_hours() if read_tle() else None
    if age is not None and age < max_age_hours:
        return
    try:
        with urllib.request.urlopen(TLE_URL, timeout=15) as r:
            text = r.read().decode().strip()
        lines = [l.strip() for l in text.splitlines() if l.strip()]
        if len(lines) >= 3 and lines[1].startswith("1 ") and lines[2].startswith("2 "):
            with open(TLE_PATH + ".tmp", "w") as f:      # a power cut must not leave half a file
                f.write("\n".join(lines[:3]) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(TLE_PATH + ".tmp", TLE_PATH)
            log("Orbit data refreshed from CelesTrak.")
        else:
            log("Got unexpected orbit data; keeping the old copy.")
    except Exception as e:
        if age is None:
            log(f"No orbit data yet and can't download it ({e}). Connect to the internet once.")
        else:
            log(f"Offline; using orbit data that is {age / 24:.1f} days old.")


def lookup_aprs_frequencies():
    """
    Ask SatNOGS DB (the open satellite transmitter database, which tracks ARISS changes)
    which ISS APRS transmitters are active right now. Saves the answer so it still works offline.
    Returns a list of MHz values, active ones first.
    """
    try:
        req = urllib.request.Request(SATNOGS_URL, headers={"User-Agent": "WardDrive-ISS-tracker"})
        with urllib.request.urlopen(req, timeout=15) as r:
            transmitters = json.load(r)
        found = []
        for t in transmitters:
            hz = t.get("downlink_low") or 0
            mhz = round(hz / 1e6, 3)
            is_aprs = "APRS" in (t.get("description") or "").upper() or "AFSK" in (t.get("mode") or "").upper()
            in_band = 144 <= mhz <= 146 or 435 <= mhz <= 438
            if is_aprs and in_band and t.get("status") == "active" and t.get("alive", True):
                if mhz not in found:
                    found.append(mhz)
        if found:
            with open(APRS_FREQ_CACHE, "w") as f:
                json.dump({"checked_utc": utcnow().isoformat(), "frequencies_mhz": found}, f)
            log(f"Active ISS APRS frequency: {', '.join(f'{x} MHz' for x in found)} (from SatNOGS)")
            return found
        log("SatNOGS lists no active ISS APRS transmitter; using last known/fallback.")
    except Exception as e:
        log(f"Couldn't check the active APRS frequency ({e}); using last known/fallback.")
    try:
        with open(APRS_FREQ_CACHE) as f:
            return json.load(f)["frequencies_mhz"]
    except Exception:
        return list(APRS_FALLBACK)


def load_satellite():
    name, l1, l2 = read_tle()
    return EarthSatellite(l1, l2, name, ts)


def next_pass(sat, here, min_el):
    """Return the next full pass as dict(rise, peak, set, max_el), all UTC datetimes."""
    t0 = ts.now()
    t1 = ts.utc(t0.utc_datetime() + timedelta(days=2))
    times, events = sat.find_events(here, t0, t1, altitude_degrees=min_el)
    rise = peak = None
    max_el = 0.0
    for t, e in zip(times, events):
        if e == 0:
            rise, peak, max_el = t, None, 0.0
        elif e == 1:
            alt, _, _ = (sat - here).at(t).altaz()
            if alt.degrees > max_el:
                max_el, peak = alt.degrees, t
        elif e == 2:
            if rise is None:          # we're already mid-pass
                rise = t0
            return {
                "rise": rise.utc_datetime(),
                "peak": (peak if peak is not None else t).utc_datetime(),
                "set": t.utc_datetime(),
                "max_el": round(max_el, 1),
            }
    return None


def look_angles(sat, here):
    alt, az, dist = (sat - here).at(ts.now()).altaz()
    return round(alt.degrees, 1), round(az.degrees, 1), round(dist.km)


def doppler_offset_hz(sat, here, freq_mhz, when=None):
    """How far the ISS signal is shifted (Hz), now or at `when`. Positive = arrives higher."""
    now = ts.now() if when is None else when
    later = ts.tt_jd(now.tt + 1 / 86400)          # one second later
    d1 = (sat - here).at(now).distance().km
    d2 = (sat - here).at(later).distance().km
    range_rate = d2 - d1                           # km/s, positive = moving away
    return -freq_mhz * 1e6 * range_rate / 299792.458


def compass(az):
    dirs = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
    return dirs[int((az + 22.5) // 45) % 8]


# ---------------------------------------------------------------- radio + logging

class PassSession:
    """One ISS pass: runs the radio in the chosen mode and collects everything into a folder."""
    RESTART_S = 5                     # wait between restarts when the radio keeps dropping out

    def __init__(self, cfg, sat, here, p, freqs):
        self.cfg = cfg
        self.sat = sat
        self.here = here
        self.p = p
        self.mode = cfg["mode"]
        self.freqs = freqs
        self.freq = self.freqs[0]
        self.is_aprs = self.mode.startswith("aprs")
        self.is_all = self.mode == "all"
        self.listening = [self.freq]  # tuned right now; mode "all" hears several at once
        self.signals = []             # mode "all": every transmission that has ended
        self.proc = None
        self.reader = None
        self.packets = 0
        self.iss_packets = 0
        self.lock = threading.Lock()
        stamp = p["rise"].strftime("%Y%m%d_%H%MZ")
        self.dir = os.path.join(cfg["passes_dir"], f"ISS_{stamp}_{self.mode}")
        os.makedirs(self.dir, exist_ok=True)
        self.csv_path = os.path.join(self.dir, "packets.csv")
        self.offset_hz = 0            # Doppler correction currently applied
        self.segment = 0              # every (re)start records to a new, numbered file
        self.started = 0.0
        self.wav = None

    # -- radio

    def receiver_cmd(self, dev, tune_hz, rate, gain, squelch, audio):
        """rtl_fm command that outputs FM audio. With the waterfall on, rtl_fm sends raw I/Q and
        waterfall_tap.py makes the same audio from it while feeding the web page's waterfall."""
        aprs = audio == "aprs"
        # squelch works on the audio inside rtl_fm, so a squelched voice pass has no waterfall
        if self.cfg.get("waterfall", True) and not squelch and os.path.exists(WATERFALL_TAP):
            opts = "--dc" if aprs else "--deemp --double"
            return (f"rtl_fm -d {dev} -f {tune_hz} -M raw -s {rate} -g {gain} - "
                    f"| '{sys.executable}' '{WATERFALL_TAP}' --rate {rate} --freq {tune_hz} {opts}")
        opts = "-l 0 -E dc" if aprs else f"-r 48k -l {squelch} -E deemp"
        return f"rtl_fm -d {dev} -f {tune_hz} -M fm -s {rate} -g {gain} {opts} -"

    def switch_to_next_frequency(self):
        """Used by aprs_both halfway through the pass."""
        i = self.freqs.index(self.freq)
        if i + 1 < len(self.freqs):
            self.stop()
            self.freq = self.freqs[i + 1]
            self.offset_hz = 0        # recalculated for the new band on the next tick
            self.start()

    def retune(self, offset_hz):
        """Doppler correction: restart the receiver a little higher/lower (about a 1 s gap)."""
        self.stop()
        self.offset_hz = offset_hz
        self.start()

    def start_monitor(self):
        """Mode "all": iss_monitor.py runs the radio and reports what it hears."""
        r = self.cfg["radio"]
        with open(MONITOR_DIREWOLF, "w") as f:       # two run at once, so no network ports
            f.write("ADEVICE null null\nCHANNEL 0\nMODEM 1200\nAGWPORT 0\nKISSPORT 0\n")
        # Doppler for the whole pass, worked out here so the monitor needs no orbit code
        start = utcnow() - timedelta(seconds=10)
        seconds = int((self.p["set"] - start).total_seconds()) + 60
        doppler = []
        for i in range(0, max(seconds, 10), 2):
            when = start + timedelta(seconds=i)
            doppler.append([when.timestamp(),
                            doppler_offset_hz(self.sat, self.here, 1e-6, ts.from_datetime(when))])
        with open(MONITOR_SETTINGS, "w") as f:
            json.dump({"device": r["device_index"], "gain": r["gain"], "outdir": self.dir,
                       "direwolf_conf": MONITOR_DIREWOLF, "waterfall": self.cfg.get("waterfall", True),
                       "doppler": doppler}, f)
        self.started = time.monotonic()
        csv_file = self._open_csv()
        self.proc = subprocess.Popen([sys.executable, MONITOR, MONITOR_SETTINGS], start_new_session=True,
                                     stdout=subprocess.PIPE, text=True, bufsize=1)
        self.reader = threading.Thread(target=self._read_monitor,
                                       args=(self.proc.stdout, csv_file), daemon=True)
        self.reader.start()
        log(f"Listening to all ISS channels: {', '.join(f'{f:.3f}' for f in self.freqs)} MHz")

    def _read_monitor(self, stdout, csv_file):
        with csv_file:
            writer = csv.writer(csv_file)
            for line in stdout:
                try:
                    e = json.loads(line)
                    if e["event"] == "tuned":
                        self.freq, self.listening = e["mhz"][0], e["mhz"]
                    elif e["event"] == "packet":
                        self._log_packet(writer, csv_file, e["line"], e["mhz"],
                                         doppler_offset_hz(self.sat, self.here, e["mhz"]))
                    elif e["event"] == "signal":
                        log(f"Signal on {e['mhz']:.3f} MHz")
                    elif e["event"] == "signal_end":
                        del e["event"]
                        e["time"] = datetime.fromtimestamp(e["time"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                        self.signals.append(e)
                        log(f"Signal on {e['mhz']:.3f} MHz ended: {e['seconds']} s, "
                            f"{e['peak_db']} dB over the noise, from: {e['origin']}")
                except (ValueError, KeyError) as ex:
                    log(f"Monitor said something odd ({ex}): {line.strip()[:120]}")

    def start(self):
        if self.is_all:
            return self.start_monitor()
        r = self.cfg["radio"]
        dev, gain, sq = r["device_index"], r["gain"], r["squelch"]
        tune_hz = int(round(self.freq * 1e6 + self.offset_hz))
        self.started = time.monotonic()
        self.segment += 1
        self.wav = os.path.join(self.dir, f"recording_{self.freq:.3f}MHz_{self.segment:02d}.wav")
        if self.is_aprs:
            make_direwolf_conf()
            # UHF has ~3x the Doppler shift (about +/-10 kHz), so listen wider there.
            rate = 48000 if self.freq > 300 else 24000
            cmd = (
                f"{self.receiver_cmd(dev, tune_hz, rate, gain, 0, 'aprs')} "
                f"| tee >(sox -q -t raw -r {rate} -e signed -b 16 -c 1 - '{self.wav}') "
                f"| direwolf -c '{DIREWOLF_CONF}' -r {rate} -t 0 -q hd -"
            )
            csv_file = self._open_csv()
            self.proc = subprocess.Popen(["bash", "-c", cmd], start_new_session=True,
                                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                         text=True, bufsize=1)
            self.reader = threading.Thread(target=self._read_packets,
                                           args=(self.proc.stdout, csv_file), daemon=True)
            self.reader.start()
        else:
            play = "| aplay -q -r 48000 -f S16_LE -t raw -c 1" if r.get("play_audio", True) else "> /dev/null"
            squelch = sq if self.mode == "voice" else 0
            rate = r["sample_rate"]
            # the tap doubles 24k to the 48k the recorder expects; other rates use rtl_fm alone
            if str(rate).lower() in ("24k", "24000"):
                source = self.receiver_cmd(dev, tune_hz, 24000, gain, squelch, "audio")
            else:
                source = (f"rtl_fm -d {dev} -f {tune_hz} -M fm -s {rate} -r 48k "
                          f"-g {gain} -l {squelch} -E deemp -")
            cmd = (
                f"{source} "
                f"| tee >(sox -q -t raw -r 48000 -e signed -b 16 -c 1 - '{self.wav}') {play}"
            )
            self.proc = subprocess.Popen(["bash", "-c", cmd], start_new_session=True)
        log(f"Tuned RTL-SDR to {tune_hz / 1e6:.4f} MHz ({self.mode}, Doppler {self.offset_hz:+.0f} Hz)")

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def restart_if_dead(self):
        """Start the receiver again if it dropped out, e.g. the dongle was unplugged."""
        if self.alive() or time.monotonic() - self.started < self.RESTART_S:
            return
        log("Radio stopped unexpectedly; restarting")
        self.stop()
        self.start()

    def stop(self):
        if not self.proc:
            return
        try:
            os.killpg(self.proc.pid, signal.SIGINT)   # SIGINT lets sox finish the WAV header
            self.proc.wait(timeout=5)
        except Exception:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except Exception:
                pass
        self.proc = None
        if self.reader:
            self.reader.join(timeout=3)
        log("Radio stopped")

    # -- APRS packet log

    def _open_csv(self):
        new = not os.path.exists(self.csv_path)
        f = open(self.csv_path, "a", newline="")
        if new:
            csv.writer(f).writerow([
                "utc_time", "frequency_mhz", "from_call", "path", "via_iss",
                "iss_elevation_deg", "iss_azimuth_deg", "iss_distance_km", "doppler_correction_hz",
                "receiver_lat", "receiver_lon", "payload",
            ])
        return f

    def _read_packets(self, stdout, csv_file):
        """Reader thread, one per receiver start. It owns csv_file and closes it at the end."""
        with csv_file:
            self._log_packets(stdout, csv_file)

    def _log_packets(self, stdout, csv_file):
        writer = csv.writer(csv_file)
        for line in stdout:
            self._log_packet(writer, csv_file, line, self.freq, self.offset_hz)

    def _log_packet(self, writer, csv_file, line, freq, offset_hz):
        m = PACKET_RE.match(line.strip())
        if not m:
            return
        src, path, payload = m.groups()
        via_iss = any(c in path.upper() for c in ISS_CALLS) or src.upper().startswith(ISS_CALLS)
        el, az, km = look_angles(self.sat, self.here)
        with self.lock:
            self.packets += 1
            if via_iss:
                self.iss_packets += 1
            writer.writerow([
                utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"), freq, src, path,
                "yes" if via_iss else "no", el, az, km, round(offset_hz),
                self.cfg["latitude"], self.cfg["longitude"], payload,
            ])
            csv_file.flush()
        log(f"{'ISS ' if via_iss else ''}packet: {src}>{path}")

    # -- after the pass

    def recordings(self):
        return sorted(glob.glob(os.path.join(self.dir, "recording_*.wav")))

    def decode_sstv(self):
        """Turn the recordings into pictures. Needs the 'sstv' Python package."""
        wavs = [w for w in self.recordings() if os.path.getsize(w) >= 100_000]
        if self.is_all:                    # a picture takes 36 s or more, on any but the packet channels
            wavs = [w for w in wavs if ".825MHz" not in w and os.path.getsize(w) >= 30 * 48_000]
        if not wavs:
            return []
        log("Looking for SSTV pictures...")
        deadline = time.monotonic() + 900
        for wav in wavs:
            out = os.path.join(self.dir, "sstv_" + os.path.basename(wav)[len("recording_"):-len(".wav")])
            try:                           # its own process, so a slow or crashing decode can't stop the tracker
                r = subprocess.run([sys.executable, "-c", SSTV_CODE, wav, out], capture_output=True, text=True,
                                   timeout=max(1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                log("SSTV decode took too long; skipped.")
                break
            if r.returncode:
                log(f"SSTV decode failed: {(r.stderr.strip().splitlines() or ['?'])[-1][:150]}")
        return sorted(os.path.basename(f) for f in glob.glob(os.path.join(self.dir, "sstv_*.png")))

    def finish(self):
        images = self.decode_sstv() if self.mode == "sstv" or self.is_all else []
        if (self.is_aprs or self.is_all) and self.packets == 0:
            log("No packets heard this pass.")
        if not self.cfg.get("keep_recordings", True) and (self.packets or images):
            for f in self.recordings():
                os.remove(f)
        p = self.p
        summary = {
            "object": "ISS (ZARYA), NORAD 25544",
            "mode": self.mode,
            "frequencies_mhz": self.freqs,
            "pass_start_utc": p["rise"].strftime("%Y-%m-%dT%H:%M:%SZ"),
            "pass_end_utc": p["set"].strftime("%Y-%m-%dT%H:%M:%SZ"),
            "max_elevation_deg": p["max_el"],
            "receiver": {
                "lat": self.cfg["latitude"],
                "lon": self.cfg["longitude"],
                "elevation_m": self.cfg.get("elevation_m", 0),
                "hardware": "Raspberry Pi 5 + RTL-SDR (receive only)",
            },
            "operator": self.cfg.get("operator", ""),
            "packets_decoded": self.packets,
            "packets_via_iss": self.iss_packets,
            "sstv_images": images,
            "signals": self.signals,
            "recordings": [os.path.basename(f) for f in self.recordings()],
            "orbit_data_age_days": round((tle_age_hours() or 0) / 24, 1),
        }
        with open(os.path.join(self.dir, "summary.json"), "w") as f:
            json.dump(summary, f, indent=2)
        bundle = shutil.make_archive(self.dir, "zip", self.dir)
        log(f"Pass saved: {bundle}  ({self.iss_packets} ISS packets, {len(images)} images)")
        return summary


# ---------------------------------------------------------------- aircraft (ADS-B) between passes

class AircraftLogger:
    """
    Between ISS passes the RTL-SDR listens to aircraft on 1090 MHz (ADS-B) using readsb,
    which runs as its own service. The tracker stops that service just before a pass, starts it
    again afterwards, and copies what readsb hears into a daily CSV log.
    """

    def __init__(self, cfg):
        a = cfg.get("adsb", {})
        self.enabled = a.get("enabled", False)
        self.service = a.get("service", "readsb")
        self.json_path = a.get("aircraft_json", "/run/readsb/aircraft.json")
        self.log_every = a.get("log_interval_seconds", 60)
        self.log_dir = a.get("log_dir", "aircraft")
        if not os.path.isabs(self.log_dir):
            self.log_dir = os.path.join(HERE, self.log_dir)
        self.cfg = cfg
        self.last_logged = {}       # hex -> time last written
        self.seen_today = set()
        self.day = None
        self.count_now = 0
        self.wdgwars = None          # WdgwarsUploader, set by main() when enabled
        self.prefix = [] if os.geteuid() == 0 else ["sudo", "-n"]
        if self.enabled:
            os.makedirs(self.log_dir, exist_ok=True)

    def _systemctl(self, action):
        if not self.enabled:
            return
        r = subprocess.run(self.prefix + ["systemctl", action, self.service],
                           capture_output=True, text=True, check=False)
        if r.returncode != 0:
            log(f"Couldn't {action} {self.service}: {r.stderr.strip() or r.stdout.strip()}")
        else:
            log(f"Aircraft receiver {action}ed")

    def pause(self):
        """Free the RTL-SDR for the ISS."""
        self._systemctl("stop")
        self.count_now = 0
        time.sleep(2)

    def resume(self):
        self._systemctl("start")

    def poll(self):
        """Read readsb's aircraft list and log each aircraft at most once per log_every seconds."""
        if not self.enabled:
            return
        try:
            with open(self.json_path) as f:
                data = json.load(f)
        except Exception:
            self.count_now = 0
            return
        now = utcnow()
        if self.day != now.date():
            self.day, self.seen_today = now.date(), set()
        path = os.path.join(self.log_dir, f"aircraft_{now:%Y-%m-%d}.csv")
        new_file = not os.path.exists(path)
        rows = []
        current = 0
        for ac in data.get("aircraft", []):
            if ac.get("seen", 99) > 30:          # stale entry
                continue
            current += 1
            hex_id = ac.get("hex", "").strip()
            if not hex_id or time.time() - self.last_logged.get(hex_id, 0) < self.log_every:
                continue
            self.last_logged[hex_id] = time.time()
            self.seen_today.add(hex_id)
            alt = ac.get("alt_baro", ac.get("altitude", ""))
            rows.append([
                now.strftime("%Y-%m-%dT%H:%M:%SZ"), hex_id, (ac.get("flight") or "").strip(),
                ac.get("lat", ""), ac.get("lon", ""), alt, ac.get("gs", ac.get("speed", "")),
                ac.get("track", ""), ac.get("squawk", ""), ac.get("rssi", ""),
                self.cfg["latitude"], self.cfg["longitude"],
            ])
        self.count_now = current
        if self.wdgwars:
            for ac in data.get("aircraft", []):
                if ac.get("seen", 99) <= 30:
                    self.wdgwars.add(ac, now)
        if rows:
            with open(path, "a", newline="") as f:
                w = csv.writer(f)
                if new_file:
                    w.writerow(["utc_time", "icao_hex", "callsign", "lat", "lon", "altitude_ft",
                                "ground_speed_kt", "track_deg", "squawk", "rssi_db",
                                "receiver_lat", "receiver_lon"])
                w.writerows(rows)
        # Forget aircraft not heard for an hour so the memory doesn't grow forever.
        cutoff = time.time() - 3600
        self.last_logged = {k: v for k, v in self.last_logged.items() if v > cutoff}


# ---------------------------------------------------------------- WDG Wars uploads (aircraft)

class WdgwarsUploader:
    """
    Sends the aircraft readsb hears to WDG Wars (wdgwars.pl), which counts them on your profile.
    Each aircraft with a position is queued once (its first sighting) and kept in a file, so the
    queue grows for as long as you like and survives reboots. It is sent automatically every
    `upload_minutes` (20 by default; 0 = only by hand), and whenever you run `iss push` (which
    drops a request file the tracker picks up). An aircraft already sent isn't queued again for `resend_hours`.

    Wire format: WDG Wars' signed JSON upload. The body is {"data", "nonce", "sig"}, where data is
    base64 of compact JSON {"networks": [], "aircraft": [...], "meshcore_nodes": []} and sig is
    HMAC-SHA256(key=API key, msg=nonce + data) in hex, sent with an X-API-Key header.
    """
    QUEUE = os.path.join(HERE, "wdgwars_queue.json")
    PUSH_REQUEST = os.path.join(HERE, "wdgwars_push.request")   # created by `iss push`
    PUSH_RESULT = os.path.join(HERE, "wdgwars_push.result")     # written when that push ends
    UA = "WardDrive-ISS-tracker/1.0 (+https://github.com/castdragon-hub/iss-tracker)"
    ICAO_RE = re.compile(r"^[0-9A-F]{6}$")

    def __init__(self, cfg):
        w = cfg.get("wdgwars", {})
        self.key = (w.get("api_key") or "").strip()
        self.enabled = bool(w.get("enabled")) and bool(self.key)
        self.url = w.get("api_url", "https://wdgwars.pl/endpoint/upload/")
        self.me_url = w.get("me_url", "https://wdgwars.pl/endpoint/me")
        mins = w.get("upload_minutes", 20) or 0
        self.every = max(5, mins) * 60 if mins > 0 else None     # None = manual (iss push) only
        self.resend = w.get("resend_hours", 24) * 3600
        self.batch = 500
        self.lock = threading.Lock()
        self.thread = None
        self.next_try = time.time() + 60          # first automatic upload a minute after start
        self.next_save = time.time() + 300
        self.state = {"queued": 0, "last_upload": None, "last_result": None,
                      "total_imported": 0, "total_already_seen": 0}
        self.pending, self.sent = {}, {}
        try:
            with open(self.QUEUE) as f:
                saved = json.load(f)
            self.pending, self.sent = saved.get("pending", {}), saved.get("sent", {})
            self.state.update(saved.get("state", {}))
        except Exception:
            pass
        if w.get("enabled") and not self.key:
            log("WDG Wars upload is enabled but wdgwars.api_key is empty; not uploading.")

    def _save(self):
        tmp = self.QUEUE + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"pending": self.pending, "sent": self.sent, "state": self.state}, f)
        os.replace(tmp, self.QUEUE)

    def add(self, ac, now):
        """Queue one readsb aircraft entry (first sighting with a position wins)."""
        icao = (ac.get("hex") or "").strip().upper()
        if not self.ICAO_RE.match(icao):                 # skips "~" non-ICAO / TIS-B addresses
            return
        lat, lon = ac.get("lat"), ac.get("lon")
        if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return
        with self.lock:
            if icao in self.pending or time.time() - self.sent.get(icao, 0) < self.resend:
                return

            def num(*keys):
                for k in keys:
                    v = ac.get(k)
                    if isinstance(v, (int, float)):
                        return int(round(v))
                return 0
            self.pending[icao] = {
                "icao": icao, "callsign": (ac.get("flight") or "").strip(),
                "lat": round(lat, 6), "lon": round(lon, 6),
                "alt_ft": num("alt_baro", "alt_geom"), "speed_kt": num("gs"),
                "heading": num("track", "true_heading"),
                "first_seen": now.strftime("%Y-%m-%d %H:%M:%S"), "type": "ADSB",
            }

    def envelope(self, records):
        payload = {"networks": [], "aircraft": records, "meshcore_nodes": []}
        data = base64.b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode()
        nonce = os.urandom(8).hex()
        sig = hmac.new(self.key.encode(), (nonce + data).encode(), hashlib.sha256).hexdigest()
        return {"data": data, "nonce": nonce, "sig": sig}

    def _post(self, url, body=None):
        headers = {"X-API-Key": self.key, "User-Agent": self.UA, "Accept": "application/json"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method="POST" if body is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                txt = r.read().decode("utf-8", "replace")
                return r.status, (json.loads(txt) if txt else {})
        except urllib.error.HTTPError as e:
            txt = e.read().decode("utf-8", "replace")
            try:
                return e.code, json.loads(txt)
            except ValueError:
                return e.code, {"error": txt[:200]}

    def check_key(self):
        """GET /me: returns (http status, response) — used by --wdgwars-check."""
        return self._post(self.me_url)

    def _upload(self, manual=False):
        try:
            self._upload_inner()
        except Exception as e:                       # never let an upload error kill the thread silently
            self.state["last_result"] = f"failed: {e}"
            log(f"WDG Wars upload failed: {e}")
        if manual:
            try:
                with open(self.PUSH_RESULT, "w") as f:
                    json.dump(self.status(), f)
            except OSError:
                pass

    def _upload_inner(self):
        with self.lock:
            records = list(self.pending.values())
        if not records:
            self.state["last_result"] = "nothing queued"
        imported = already = 0
        for i in range(0, len(records), self.batch):
            chunk = records[i:i + self.batch]
            try:
                status, resp = self._post(self.url, self.envelope(chunk))
            except Exception as e:
                self.state["last_result"] = f"offline or failed: {e.__class__.__name__}"
                self.next_try = time.time() + 600
                break
            if status == 429 or status == 413:
                wait = float(resp.get("retry_after") or 60)
                self.state["last_result"] = f"HTTP {status}, retrying in {int(wait)} s"
                self.next_try = time.time() + max(wait, 60)
                break
            if status >= 400 or resp.get("ok") is False:
                err = resp.get("error") or resp.get("message") or f"HTTP {status}"
                self.state["last_result"] = f"rejected: {err}"
                log(f"WDG Wars upload rejected ({status}): {err}")
                self.next_try = time.time() + (3600 if 400 <= status < 500 else 600)
                break
            imported += int(resp.get("aircraft_imported", resp.get("imported", 0)) or 0)
            already += int(resp.get("aircraft_already_seen", resp.get("already_seen", 0)) or 0)
            with self.lock:
                for r in chunk:
                    self.sent[r["icao"]] = time.time()
                    self.pending.pop(r["icao"], None)
            if resp.get("new_badges"):
                log(f"WDG Wars: new badge(s) {resp['new_badges']}")
        else:
            if records:
                self.state["last_result"] = f"ok: sent {len(records)}, {imported} new, {already} already seen"
                self.state["total_imported"] += imported
                self.state["total_already_seen"] += already
                log(f"WDG Wars upload: {len(records)} aircraft, {imported} new, {already} already seen")
        self.state["last_upload"] = utcnow().isoformat()
        with self.lock:
            cutoff = time.time() - self.resend
            self.sent = {k: v for k, v in self.sent.items() if v > cutoff}
            self._save()

    def tick(self):
        """Call from the main loop: saves the queue every few minutes, and starts an upload when
        `iss push` asked for one or the automatic interval is due."""
        if self.thread and self.thread.is_alive():
            return
        if time.time() >= self.next_save:
            self.next_save = time.time() + 300
            with self.lock:
                self._save()
        manual = os.path.exists(self.PUSH_REQUEST)
        if manual:
            try:
                os.remove(self.PUSH_REQUEST)
            except OSError:
                pass
            if not self.enabled:
                self.state["last_result"] = ("not sent: set wdgwars.enabled to true and "
                                             "wdgwars.api_key in config.json")
                with open(self.PUSH_RESULT, "w") as f:
                    json.dump(self.status(), f)
                return
        elif not (self.enabled and self.every and self.pending and time.time() >= self.next_try):
            return
        if self.every:
            self.next_try = time.time() + self.every
        self.thread = threading.Thread(target=self._upload, args=(manual,), daemon=True)
        self.thread.start()

    def status(self):
        with self.lock:
            return dict(self.state, queued=len(self.pending), enabled=self.enabled)


# ---------------------------------------------------------------- Bluetooth beacon for Crow

class BleBeacon:
    """
    Advertises the ISS status over Bluetooth LE so Crow (or any BLE scanner) sees a node
    called "WD-ISS". Uses BlueZ's btmgmt, which ships with Raspberry Pi OS.

    Manufacturer data (company ID 0xFFFF = test/unassigned), little-endian:
      'I' 'S' 'S'            magic
      u8   version (1)
      u8   state  bits 0-1: 0 idle, 1 alert, 2 tracking, 3 processing; bit 7: SSTV event notice
      u16  minutes until the next rise (0 while tracking, 0xFFFF if unknown)
      u8   max elevation of the next/current pass, degrees
      u32  frequency in kHz (e.g. 437825)
      u16  ISS packets heard this pass
    """
    STATES = {"idle": 0, "alert": 1, "tracking": 2, "processing": 3}

    def __init__(self, cfg):
        self.enabled = cfg.get("bluetooth_beacon", True)
        self.name = cfg.get("beacon_name", "WD-ISS")[:8]
        self.last_payload = None
        self.last_sent = 0
        self.prefix = [] if os.geteuid() == 0 else ["sudo", "-n"]
        if self.enabled:
            for args in (["power", "on"], ["le", "on"]):
                self._btmgmt(args)

    def _btmgmt(self, args):
        try:
            # input="" gives btmgmt a pipe for stdin; with /dev/null (as under systemd)
            # it never returns.
            r = subprocess.run(self.prefix + ["btmgmt"] + args, capture_output=True,
                               text=True, timeout=10, input="")
            return r.returncode == 0
        except Exception:
            return False

    def update(self, status):
        if not self.enabled:
            return
        state = self.STATES.get(status.get("state"), 0)
        if status.get("sstv_notice"):
            state |= 0x80
        secs = status.get("seconds_to_rise")
        mins = 0xFFFF if secs is None else min(0xFFFE, secs // 60)
        freq_khz = int(round(status.get("frequency_mhz", 0) * 1000))
        mfr = (b"\xff\xff" + b"ISS" + struct.pack("<BBHBIH", 1, state, mins,
               max(0, min(90, int(status.get("max_elevation_deg") or 0))),
               freq_khz, min(0xFFFF, status.get("iss_packets", 0))))
        name = self.name.encode()
        payload = bytes([len(name) + 1, 0x09]) + name + bytes([len(mfr) + 1, 0xFF]) + mfr
        # Only re-send when something changed, and not more than every 5 seconds.
        if payload == self.last_payload or time.time() - self.last_sent < 5:
            return
        # -c (connectable) makes the kernel advertise from the Pi's fixed public address.
        # Without it, non-connectable adverts get a fresh random address on every update,
        # and scanners like Crow see each one as a new node.
        if self._btmgmt(["add-adv", "-c", "-d", payload.hex(), "1"]):
            self.last_payload, self.last_sent = payload, time.time()
        else:
            if self.last_payload is None:
                log("Bluetooth beacon couldn't start (needs btmgmt with sudo; see README).")
            self.last_sent = time.time()


# ---------------------------------------------------------------- SSTV event watcher

MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
_MON = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"


def sstv_event_date_soon(sentence, days_ahead=30):
    """True if the sentence names a calendar date between yesterday and days_ahead from now."""
    s = sentence.lower()
    today = utcnow().date()
    found = []
    for m in re.finditer(r"\b(20\d\d)-(\d\d)-(\d\d)\b", s):
        found.append((int(m[1]), int(m[2]), int(m[3])))
    for m in re.finditer(_MON + r"\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:[^.]{0,12}?(20\d\d))?", s):
        found.append((int(m[3]) if m[3] else None, MONTHS[m[1]], int(m[2])))
    for m in re.finditer(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+" + _MON + r"(?:\s+(20\d\d))?", s):
        found.append((int(m[3]) if m[3] else None, MONTHS[m[2]], int(m[1])))
    for m in re.finditer(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b", s):     # US style m/d[/y]
        y = int(m[3]) if m[3] else None
        if y is not None and y < 100:
            y += 2000
        found.append((y, int(m[1]), int(m[2])))
    for y, mo, d in found:
        for year in ([y] if y else [today.year, today.year + 1]):
            try:
                delta = (datetime(year, mo, d).date() - today).days
            except ValueError:
                continue
            if -1 <= delta <= days_ahead:
                return True
    return False


class SstvWatcher:
    """
    Checks the ARISS 'current status of ISS stations' page every few hours (when online)
    and raises a notice when it mentions SSTV. Heuristic: it reads the page text,
    so treat the notice as "go look", and switch mode to "sstv" for the event.
    """
    URL = "https://www.ariss.org/current-status-of-iss-stations.html"
    CACHE = os.path.join(HERE, "sstv_notice.json")

    def __init__(self, cfg):
        self.enabled = cfg.get("sstv_event_alerts", True)
        self.interval = cfg.get("sstv_check_hours", 6) * 3600
        self.last_check = 0
        self.notice = None
        try:
            with open(self.CACHE) as f:
                self.notice = json.load(f)
        except Exception:
            pass

    def check(self):
        """Returns True if a NEW SSTV notice appeared."""
        if not self.enabled or time.time() - self.last_check < self.interval:
            return False
        self.last_check = time.time()
        try:
            req = urllib.request.Request(self.URL, headers={"User-Agent": "WardDrive-ISS-tracker"})
            with urllib.request.urlopen(req, timeout=20) as r:
                html = r.read().decode("utf-8", "replace")
        except Exception:
            return False
        text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html, flags=re.S | re.I)
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"&nbsp;|&#160;", " ", text)
        text = re.sub(r"\s+", " ", text)
        # Only count sentences that mention SSTV *and* a date from yesterday to 30 days out.
        # The page always carries a generic "we schedule SSTV events periodically" line,
        # which has no date and must not raise an alert.
        sentences = [x.strip() for x in re.split(r"(?<=[.!?])\s+", text)
                     if "SSTV" in x.upper() and len(x) < 400 and sstv_event_date_soon(x)]
        if not sentences:
            if self.notice:
                self.notice = None
                try:
                    os.remove(self.CACHE)
                except OSError:
                    pass
            return False
        summary = " ".join(sentences[:3])
        if self.notice and self.notice.get("text") == summary:
            return False
        self.notice = {"text": summary, "seen_utc": utcnow().isoformat(), "source": self.URL}
        with open(self.CACHE, "w") as f:
            json.dump(self.notice, f, indent=2)
        log(f"SSTV notice from ARISS: {summary}")
        return True


# ---------------------------------------------------------------- email after each pass

class PassEmailer:
    """
    Emails a report after every ISS pass: the packets heard (in the message and as CSV),
    the pass summary, and any SSTV pictures. Passes are queued in email_outbox.json and
    sent whenever the Pi is online, so passes heard in the car arrive once it's back on Wi-Fi.
    Sending runs in its own thread, so a slow connection never delays the next pass.
    """

    OUTBOX = os.path.join(HERE, "email_outbox.json")
    MAX_ATTACH = 20 * 1024 * 1024      # Gmail's limit is 25 MB per message

    def __init__(self, cfg):
        e = cfg.get("email", {})
        self.enabled = bool(e.get("enabled"))
        self.host = e.get("smtp_host", "smtp.gmail.com")
        self.port = int(e.get("smtp_port", 465))
        self.user = e.get("username", "")
        self.password = (e.get("app_password") or "").replace(" ", "")
        self.to = e.get("to") or self.user
        self.only_heard = bool(e.get("only_when_packets_heard", False))
        self.attach_audio = bool(e.get("attach_audio", False))
        self.retry_s = 120
        self.last_try = 0
        self.last_result = ""
        self.lock = threading.Lock()       # guards outbox and its file
        self.thread = None
        try:
            with open(self.OUTBOX) as f:
                self.outbox = json.load(f)
        except Exception:
            self.outbox = []
        if self.enabled and not (self.user and self.password):
            log("Email is enabled but email.username / email.app_password is empty; not sending.")
            self.enabled = False

    def _save(self):
        with open(self.OUTBOX + ".tmp", "w") as f:
            json.dump(self.outbox, f)
        os.replace(self.OUTBOX + ".tmp", self.OUTBOX)

    def queue(self, pass_dir, summary):
        if not self.enabled:
            return
        if self.only_heard and not (summary.get("packets_decoded") or summary.get("sstv_images")
                                    or any(x["origin"] != "local" for x in summary.get("signals", []))):
            return
        with self.lock:
            if pass_dir not in self.outbox:
                self.outbox.append(pass_dir)
                self._save()
        self.last_try = 0               # try right away

    def done(self, pass_dir):
        """Take a pass off the queue."""
        with self.lock:
            if pass_dir in self.outbox:
                self.outbox.remove(pass_dir)
                self._save()

    def tick(self):
        """Call from the main loop: starts sending the oldest queued report when one is due."""
        if self.thread and self.thread.is_alive():
            return
        if not (self.enabled and self.outbox) or time.time() - self.last_try < self.retry_s:
            return
        self.last_try = time.time()
        self.thread = threading.Thread(target=self._send_queued, args=(self.outbox[0],), daemon=True)
        self.thread.start()

    def _send_queued(self, pass_dir):
        try:
            if not os.path.isdir(pass_dir):
                self.done(pass_dir)
                return
            self.send(pass_dir)
            self.done(pass_dir)
            self.last_result = f"sent {os.path.basename(pass_dir)} ({datetime.now():%a %b %d %I:%M %p})"
            log(f"Emailed pass report: {os.path.basename(pass_dir)}")
        except Exception as ex:          # offline (car) or a bad password: keep it and retry
            self.last_result = f"waiting to send {len(self.outbox)} ({type(ex).__name__}: {ex})"[:200]

    def build(self, pass_dir):
        try:
            with open(os.path.join(pass_dir, "summary.json")) as f:
                s = json.load(f)
        except Exception:
            s = {}
        rows = []
        try:
            with open(os.path.join(pass_dir, "packets.csv"), newline="") as f:
                rows = list(csv.DictReader(f))
        except Exception:
            pass

        def local(t):
            try:
                return datetime.strptime(t, "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=timezone.utc).astimezone().strftime("%a %b %d %I:%M:%S %p")
            except Exception:
                return t or "?"

        via = sum(1 for r in rows if r.get("via_iss") == "yes")
        images = s.get("sstv_images", [])
        signals = [x for x in s.get("signals", []) if x.get("origin") != "local"]
        start = local(s.get("pass_start_utc"))
        if images:
            headline = f"{len(images)} SSTV picture(s)"
        elif rows:
            headline = f"{len(rows)} packet(s), {via} via ISS"
        elif signals:
            headline = f"{len(signals)} signal(s), no packets"
        else:
            headline = "nothing heard" if s.get("mode") == "all" else "no packets"
        msg = EmailMessage()
        short = start[:-6] + start[-3:] if start != "?" else ""      # drop the seconds
        msg["Subject"] = f"ISS pass {short}: {headline}"
        msg["From"] = self.user
        msg["To"] = self.to

        lines = [
            f"ISS pass report ({os.path.basename(pass_dir)})",
            "",
            f"Start:          {start}",
            f"End:            {local(s.get('pass_end_utc'))}",
            f"Max elevation:  {s.get('max_elevation_deg', '?')} deg",
            f"Mode:           {s.get('mode', '?')}   "
            f"frequencies: {', '.join(f'{x} MHz' for x in s.get('frequencies_mhz', []))}",
            f"Packets:        {len(rows)} decoded, {via} via ISS",
            f"SSTV pictures:  {len(images)}",
            f"Recordings:     {', '.join(s.get('recordings', [])) or 'none'}"
            + ("" if self.attach_audio else "  (on the Pi, not attached)"),
            f"Orbit data age: {s.get('orbit_data_age_days', '?')} days",
            "",
        ]
        if s.get("signals"):
            who = {"iss": "moves like the ISS", "local": "on the ground, not the ISS"}
            lines.append("Signals heard:")
            for x in s["signals"]:
                lines.append(f"  {local(x.get('time'))}  {x.get('mhz')} MHz  {x.get('seconds')} s  "
                             f"{x.get('peak_db')} dB  {who.get(x.get('origin'), 'source unclear')}  {x.get('file')}")
            lines.append("")
        if rows:
            lines.append("Packets heard:")
            for r in rows:
                lines.append(
                    f"  {local(r.get('utc_time'))}  {r.get('frequency_mhz')} MHz  "
                    f"{'via ISS' if r.get('via_iss') == 'yes' else 'direct '}  "
                    f"el {r.get('iss_elevation_deg')} deg  {r.get('from_call')} > {r.get('path')}")
                lines.append(f"      {r.get('payload', '').strip()}")
        elif not signals:
            lines.append("Nothing was decoded this pass. Low passes are often quiet, and the ISS")
            lines.append("radio isn't always on or busy.")
        lines += ["", "-- ISS tracker (github.com/castdragon-hub/iss-tracker)"]
        msg.set_content("\n".join(lines))

        size = 0
        attach = [os.path.join(pass_dir, n) for n in ("summary.json", "packets.csv")]
        attach += [os.path.join(pass_dir, n) for n in images]
        if self.attach_audio:
            attach += sorted(glob.glob(os.path.join(pass_dir, "recording_*.wav")))
        for path in attach:
            if not os.path.exists(path):
                continue
            n = os.path.getsize(path)
            if size + n > self.MAX_ATTACH:
                continue
            size += n
            kind = {"png": ("image", "png"), "wav": ("audio", "wav"), "csv": ("text", "csv"),
                    "json": ("application", "json")}.get(path.rsplit(".", 1)[-1], ("application", "octet-stream"))
            with open(path, "rb") as f:
                msg.add_attachment(f.read(), maintype=kind[0], subtype=kind[1],
                                   filename=os.path.basename(path))
        return msg

    def send(self, pass_dir):
        msg = self.build(pass_dir)
        with smtplib.SMTP_SSL(self.host, self.port, context=ssl.create_default_context(), timeout=30) as s:
            s.login(self.user, self.password)
            s.send_message(msg)

    def status(self):
        return {"enabled": self.enabled, "queued": len(self.outbox), "last_result": self.last_result}


# ---------------------------------------------------------------- main loop

def main():
    cfg = load_config()
    if cfg["latitude"] == 0 and cfg["longitude"] == 0:
        sys.exit("Set your latitude and longitude in config.json first.")
    if cfg["mode"] not in MODE_FREQS:
        sys.exit(f"mode in config.json must be one of: {', '.join(MODE_FREQS)}")
    if not os.path.isabs(cfg["passes_dir"]):
        cfg["passes_dir"] = os.path.join(HERE, cfg["passes_dir"])
    os.makedirs(cfg["passes_dir"], exist_ok=True)

    here = wgs84.latlon(cfg["latitude"], cfg["longitude"], elevation_m=cfg.get("elevation_m", 0))
    make_beep()

    session = None
    last_summary = None
    beacon = BleBeacon(cfg)
    aircraft = AircraftLogger(cfg)
    wdgwars = WdgwarsUploader(cfg)
    if aircraft.enabled:
        aircraft.wdgwars = wdgwars      # queue planes even before a key is set; `iss push` sends them
    aircraft.resume()
    emailer = PassEmailer(cfg)
    sstv_watch = SstvWatcher(cfg)
    doppler_on = cfg.get("doppler_correction", True)
    doppler_step = cfg.get("doppler_step_hz", 3000)
    auto = cfg["mode"] == "aprs_auto"
    mode_freqs = lookup_aprs_frequencies() if auto else MODE_FREQS[cfg["mode"]]

    def shutdown(*_):
        if session:
            session.stop()
            session.finish()
            run_hook(cfg["hooks"].get("after_pass"), "Handing RTL-SDR back")
            aircraft.resume()
        sys.exit(0)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    state = "idle"
    sat, p = None, None
    last_refresh_check = 0

    while True:
        now = utcnow()

        # Re-check orbit data hourly (only when idle: the downloads could delay a pass).
        if state == "idle" and (sat is None or time.time() - last_refresh_check > 3600):
            refresh_tle(cfg["tle_max_age_hours"])
            last_refresh_check = time.time()
            if sstv_watch.check():
                beep(cfg, 2)
            if not read_tle():
                time.sleep(60)
                continue
            sat = load_satellite()
            p = None
        if p is None or (state != "tracking" and now > p["set"]):
            state = "idle"            # also when an alerted pass was missed, e.g. the clock jumped
            p = next_pass(sat, here, cfg["min_elevation_deg"])
            if p:
                log(f"Next pass {p['rise'].astimezone():%a %H:%M}, max {p['max_el']}°, "
                    f"{(p['set'] - p['rise']).seconds // 60} min")

        el, az, km = look_angles(sat, here)
        status = {
            "state": state,
            "mode": cfg["mode"],
            "frequency_mhz": session.freq if session else mode_freqs[0],
            "planned_frequencies_mhz": mode_freqs,
            "updated": now.isoformat(),
            "iss_elevation_deg": el,
            "iss_azimuth_deg": az,
            "iss_direction": compass(az),
            "iss_distance_km": km,
            "tle_age_days": round((tle_age_hours() or 0) / 24, 1),
            "last_pass": last_summary,
            "sstv_notice": sstv_watch.notice,
        }

        if p:
            until_rise = (p["rise"] - now).total_seconds()
            until_set = (p["set"] - now).total_seconds()
            status.update({
                "next_rise": p["rise"].isoformat(),
                "next_set": p["set"].isoformat(),
                "max_elevation_deg": p["max_el"],
                "seconds_to_rise": max(0, int(until_rise)),
                "seconds_to_set": max(0, int(until_set)),
            })

            if state == "idle" and 0 < until_rise <= cfg["alert_minutes"] * 60:
                state = "alert"
                log(f"ISS rises in {int(until_rise // 60)} min — alerting")
                if auto:
                    mode_freqs = lookup_aprs_frequencies()   # set the right frequency before the pass
                beep(cfg, 3)

            if state in ("idle", "alert") and until_rise <= 0 < until_set:
                state = "tracking"
                beep(cfg, 1)
                aircraft.pause()
                run_hook(cfg["hooks"].get("before_pass"), "Freeing RTL-SDR")
                time.sleep(1)
                session = PassSession(cfg, sat, here, p, mode_freqs)
                if doppler_on and session.is_aprs:
                    session.offset_hz = doppler_offset_hz(sat, here, session.freq)
                session.start()

            if state == "tracking":
                status["listening_mhz"] = session.listening
                status["signals_heard"] = len(session.signals)
                status["packets_heard"] = session.packets
                status["iss_packets"] = session.iss_packets
                if until_set <= 0:
                    session.stop()
                    run_hook(cfg["hooks"].get("after_pass"), "Handing RTL-SDR back")
                    aircraft.resume()
                    state = "processing"
                    status["state"] = state
                    write_status(cfg, status)
                    last_summary = session.finish()
                    emailer.queue(session.dir, last_summary)
                    session = None
                    state = "idle"
                    p = None
                elif (session.is_aprs and len(session.freqs) > 1 and session.freq == session.freqs[0]
                      and now >= p["rise"] + (p["set"] - p["rise"]) / 2):
                    log("Halfway through the pass; switching APRS frequency")
                    session.switch_to_next_frequency()
                elif doppler_on and session.is_aprs and abs(
                        doppler_offset_hz(sat, here, session.freq) - session.offset_hz) >= doppler_step:
                    session.retune(doppler_offset_hz(sat, here, session.freq))
                else:
                    session.restart_if_dead()

        if state != "tracking":
            aircraft.poll()
        status["aircraft_now"] = aircraft.count_now if state != "tracking" else 0
        status["aircraft_today"] = len(aircraft.seen_today)
        wdgwars.tick()
        status["wdgwars"] = wdgwars.status()
        if state != "tracking":
            emailer.tick()
        status["email"] = emailer.status()
        status["state"] = state
        write_status(cfg, status)
        beacon.update(status)
        time.sleep(1 if state == "tracking" else 5)


def wdgwars_check():
    """python3 iss_tracker.py --wdgwars-check : test the API key without uploading anything."""
    up = WdgwarsUploader(load_config())
    if not up.key:
        sys.exit("No wdgwars.api_key in config.json.")
    status, resp = up.check_key()
    if status == 200 and resp.get("ok", True) is not False:
        print(f"Key OK: {resp.get('username', '?')}  aircraft={resp.get('aircraft', '?')}  "
              f"wifi={resp.get('wifi', '?')}  total={resp.get('total', '?')}")
        print(f"{len(up.pending)} aircraft queued for the next push.")
    else:
        sys.exit(f"Key check failed (HTTP {status}): {resp.get('error') or resp}")


def email_passes(send_all):
    """--email-test: email the latest pass now.  --email-all: email every saved pass."""
    cfg = load_config()
    em = PassEmailer(cfg)
    if not em.enabled:
        sys.exit("Email isn't set up: set email.enabled, email.username and email.app_password in config.json.")
    pdir = cfg["passes_dir"] if os.path.isabs(cfg["passes_dir"]) else os.path.join(HERE, cfg["passes_dir"])
    dirs = sorted(d for d in glob.glob(os.path.join(pdir, "ISS_*")) if os.path.isdir(d))
    if not dirs:
        sys.exit("No passes saved yet.")
    for d in (dirs if send_all else dirs[-1:]):
        try:
            em.send(d)
            print(f"Sent {os.path.basename(d)} to {em.to}")
        except smtplib.SMTPAuthenticationError:
            sys.exit("Gmail refused the login: check email.username and email.app_password "
                     "(it must be an app password, not your normal password).")
        except Exception as ex:
            sys.exit(f"Couldn't send {os.path.basename(d)}: {ex}")
        em.done(d)


if __name__ == "__main__":
    if "--wdgwars-check" in sys.argv:
        wdgwars_check()
    elif "--email-test" in sys.argv or "--email-all" in sys.argv:
        email_passes("--email-all" in sys.argv)
    else:
        main()
