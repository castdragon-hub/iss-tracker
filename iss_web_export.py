#!/usr/bin/env python3
"""Copies the ISS tracker's live status (and a pass/packet history) into
/var/www/html/iss so the web page at http://<pi>/iss/ can read it.
(lighttpd runs with a private /tmp, so it can't read /tmp/iss_status.json.)"""
import csv, glob, json, os, shutil, time

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = "/var/www/html/iss"
WATERFALL = "/dev/shm/iss_waterfall.json"   # written by waterfall_tap.py during a pass


def write(name, data):
    tmp = os.path.join(OUT, name + ".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, os.path.join(OUT, name))


def status_file():
    try:
        with open(os.path.join(HERE, "config.json")) as f:
            return json.load(f).get("status_file", "/tmp/iss_status.json")
    except Exception:
        return "/tmp/iss_status.json"


def export_status(path):
    try:
        with open(path) as f:
            s = json.load(f)
    except Exception:
        return
    lp = s.get("last_pass") or {}
    if isinstance(lp.get("recordings"), list):
        lp["recordings"] = len(lp["recordings"])
    write("status.json", s)


def export_history():
    passes, packets = [], []
    for d in sorted(glob.glob(os.path.join(HERE, "passes", "ISS_*")), reverse=True):
        if not os.path.isdir(d):
            continue
        try:
            with open(os.path.join(d, "summary.json")) as f:
                sm = json.load(f)
        except Exception:
            continue
        passes.append({
            "start": sm.get("pass_start_utc"), "end": sm.get("pass_end_utc"),
            "max_el": sm.get("max_elevation_deg"),
            "packets": sm.get("packets_decoded", 0),
            "via_iss": sm.get("packets_via_iss", 0),
            "images": len(sm.get("sstv_images") or []),
        })
        try:
            with open(os.path.join(d, "packets.csv"), newline="") as f:
                for r in csv.DictReader(f):
                    packets.append({k: r.get(k) for k in (
                        "utc_time", "frequency_mhz", "from_call", "path", "via_iss",
                        "iss_elevation_deg", "iss_azimuth_deg", "iss_distance_km",
                        "doppler_correction_hz", "payload")})
        except Exception:
            pass
    packets.sort(key=lambda p: p.get("utc_time") or "", reverse=True)
    write("history.json", {"passes": passes, "packets": packets})
    try:
        shutil.copyfile(os.path.join(HERE, "iss.tle"), os.path.join(OUT, "tle.txt"))
    except Exception:
        pass


def main():
    os.makedirs(OUT, exist_ok=True)
    link = os.path.join(OUT, "waterfall.json")
    if not os.path.islink(link):
        os.symlink(WATERFALL, link)
    last_hist = 0
    while True:
        export_status(status_file())
        if time.time() - last_hist > 60:
            export_history()
            last_hist = time.time()
        time.sleep(3)


if __name__ == "__main__":
    main()
