#!/usr/bin/env python3
"""iss — quick health check for the ISS tracker.

  iss          status, next pass, APRS packets from recent passes
  iss log      follow the tracker's live log (Ctrl+C to stop)
  iss packets  every APRS packet heard, all passes
"""
import csv, glob, json, os, pwd, subprocess, sys
from datetime import datetime, timezone

HOME = pwd.getpwuid(1000).pw_dir
TRACKER = os.path.join(HOME, "iss_tracker")
STATUS = "/tmp/iss_status.json"
G, Y, R, B, X = "\033[32m", "\033[33m", "\033[31m", "\033[1m", "\033[0m"


def sh(*cmd):
    return subprocess.run(cmd, capture_output=True, text=True).stdout.strip()


def local(iso):
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%a %b %d  %I:%M %p")
    except Exception:
        return "?"


def mins(s):
    s = int(s or 0)
    return f"{s // 3600}h {s % 3600 // 60}m" if s >= 3600 else f"{s // 60}m {s % 60}s"


def pass_dirs():
    return sorted(d for d in glob.glob(os.path.join(TRACKER, "passes", "ISS_*")) if os.path.isdir(d))


def packets(d):
    f = os.path.join(d, "packets.csv")
    if not os.path.exists(f):
        return []
    with open(f, newline="") as fh:
        return list(csv.DictReader(fh))


def show_packet(p):
    iss = f"{G}via ISS{X}" if p.get("via_iss") == "yes" else "direct "
    print(f"  {p['utc_time']}  {p['frequency_mhz']:>8} MHz  {iss}  {B}{p['from_call']:<10}{X} "
          f"{(p.get('payload') or '')[:60]}")


if len(sys.argv) > 1 and sys.argv[1] == "log":
    os.execvp("journalctl", ["journalctl", "-u", "iss-tracker", "-f", "-n", "40", "-o", "cat"])

if len(sys.argv) > 1 and sys.argv[1] == "packets":
    for d in pass_dirs():
        ps = packets(d)
        print(f"{B}{os.path.basename(d)}{X}  {len(ps)} packets")
        for p in ps:
            show_packet(p)
    sys.exit()

# --- service health
active = sh("systemctl", "is-active", "iss-tracker")
setup = sh("systemctl", "is-active", "iss-tracker-setup")
print(f"{B}ISS tracker{X}   service: {G if active == 'active' else R}{active}{X}", end="")
if setup in ("active", "activating"):
    print(f"   {Y}(first-time setup still running — see /boot/firmware/iss_tracker/setup.log){X}", end="")
print()

sdr = "found" if "Realtek" in sh("lsusb") or "RTL28" in sh("lsusb") else "NOT FOUND"
print(f"RTL-SDR:       {G if sdr == 'found' else R}{sdr}{X}")
readsb = sh("systemctl", "is-active", "readsb")
print(f"Aircraft (readsb): {readsb}")

# --- live status
try:
    st = json.load(open(STATUS))
except Exception:
    print(f"{R}No status file yet ({STATUS}). The tracker isn't running or just started.{X}")
    print("Try:  iss log")
    sys.exit(1)

age = (datetime.now(timezone.utc) - datetime.fromisoformat(st["updated"])).total_seconds()
state = st.get("state", "?")
colour = {"tracking": G, "alert": Y}.get(state, "")
print(f"State:         {colour}{B}{state.upper()}{X}   (updated {int(age)}s ago{', STALE' if age > 60 else ''})")
print(f"Mode:          {st.get('mode')}  on {st.get('frequency_mhz')} MHz")
print(f"ISS now:       {st.get('iss_direction')}  elevation {st.get('iss_elevation_deg')}°  "
      f"{st.get('iss_distance_km')} km away")
print(f"Orbit data:    {st.get('tle_age_days')} days old")
if state == "tracking":
    print(f"{G}{B}ISS OVERHEAD — sets in {mins(st.get('seconds_to_set'))}.  "
          f"Packets so far: {st.get('packets_heard', 0)} ({st.get('iss_packets', 0)} via ISS){X}")
elif st.get("next_rise"):
    print(f"Next pass:     {local(st['next_rise'])}  (in {mins(st.get('seconds_to_rise'))}), "
          f"max {st.get('max_elevation_deg')}°")
print(f"Aircraft:      {st.get('aircraft_now', 0)} now, {st.get('aircraft_today', 0)} today")
if st.get("sstv_notice"):
    print(f"{Y}SSTV notice:   {st['sstv_notice']}{X}")

# --- APRS from recent passes
dirs = pass_dirs()
total = sum(len(packets(d)) for d in dirs)
print(f"\n{B}APRS{X}: {len(dirs)} passes recorded, {total} packets total")
for d in dirs[-5:]:
    ps = packets(d)
    via = sum(p.get("via_iss") == "yes" for p in ps)
    print(f"  {os.path.basename(d):<32} {len(ps):>3} packets  ({via} via ISS)")
recent = [p for d in dirs[-3:] for p in packets(d)][-8:]
if recent:
    print(f"\n{B}Latest packets{X}")
    for p in recent:
        show_packet(p)
elif not dirs:
    print("  No passes yet. Packets only come in while the ISS is overhead (a few 10-minute passes a day).")
print("\n'iss log' = live log    'iss packets' = all packets")
