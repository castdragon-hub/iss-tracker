#!/usr/bin/env python3
"""Copies the ISS tracker's live status (and a pass/packet history) into
/var/www/html/iss so the web page at http://<pi>/iss/ can read it.
(lighttpd runs with a private /tmp, so it can't read /tmp/iss_status.json.)"""
import csv, glob, json, os, shutil, time

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = "/var/www/html/iss"
WATERFALL = "/dev/shm/iss_waterfall.json"   # written by waterfall_tap.py during a pass
MAX_PASSES, MAX_PACKETS, MAX_SIGNALS = 12, 25, 10    # how many the page lists


def write(name, data):
    tmp = os.path.join(OUT, name + ".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, os.path.join(OUT, name))


def timezone():
    """The Pi's time zone name, e.g. America/New_York, so the page shows the Pi's local time."""
    _, found, name = os.path.realpath("/etc/localtime").partition("zoneinfo/")
    return name if found else None


def load_config():
    try:
        with open(os.path.join(HERE, "config.json")) as f:
            return json.load(f)
    except Exception:
        return {}


def export_status(path):
    try:
        with open(path) as f:
            s = json.load(f)
    except Exception:
        return
    lp = s.get("last_pass") or {}
    if isinstance(lp.get("recordings"), list):
        lp["recordings"] = len(lp["recordings"])
    s["timezone"] = timezone()
    write("status.json", s)


def summaries(passes_dir):
    """[(summary.json path, time written)] of every finished pass, newest pass first."""
    found = []
    # join keeps an absolute passes_dir as it is
    for path in glob.glob(os.path.join(HERE, passes_dir, "ISS_*", "summary.json")):
        try:
            found.append((path, os.stat(path).st_mtime_ns))
        except OSError:
            pass
    return sorted(found, reverse=True)


def export_history(found):
    """The page shows the latest passes and ISS packets plus the totals, so send only those."""
    passes, packets, signals = [], [], []
    for path, _ in found:
        d = os.path.dirname(path)
        try:
            with open(path) as f:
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
        # mode "all": transmissions heard, except those that turned out to come from the ground
        signals += [{k: x.get(k) for k in ("time", "mhz", "seconds", "peak_db", "origin")}
                    for x in sm.get("signals") or [] if x.get("origin") != "local"]
        try:
            with open(os.path.join(d, "packets.csv"), newline="") as f:
                for r in csv.DictReader(f):
                    if r.get("via_iss") == "yes":
                        packets.append({k: r.get(k) for k in (
                            "utc_time", "frequency_mhz", "from_call", "iss_elevation_deg",
                            "iss_azimuth_deg", "iss_distance_km", "payload")})
        except Exception:
            pass
    signals.sort(key=lambda x: x.get("time") or "", reverse=True)
    packets.sort(key=lambda p: p.get("utc_time") or "", reverse=True)
    write("history.json", {"passes": passes[:MAX_PASSES], "pass_count": len(passes),
                           "packets": packets[:MAX_PACKETS], "packet_count": len(packets),
                           "signals": signals[:MAX_SIGNALS], "signal_count": len(signals)})


def export_tle():
    try:
        shutil.copyfile(os.path.join(HERE, "iss.tle"), os.path.join(OUT, "tle.txt"))
    except Exception:
        pass


def main():
    os.makedirs(OUT, exist_ok=True)
    link = os.path.join(OUT, "waterfall.json")
    if not os.path.islink(link):
        os.symlink(WATERFALL, link)
    last_check, exported = 0, None
    while True:
        cfg = load_config()
        export_status(cfg.get("status_file", "/tmp/iss_status.json"))
        if time.time() - last_check > 60:
            last_check = time.time()
            export_tle()
            found = summaries(cfg.get("passes_dir", "passes"))
            if found != exported:              # only re-read the passes when one was added
                export_history(found)
                exported = found
        time.sleep(3)


if __name__ == "__main__":
    main()
