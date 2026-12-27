#!/bin/bash
# ISS tracker for Ward Drive: one-line installer / updater for a Raspberry Pi running Raspberry Pi OS.
#
#   curl -sSL https://raw.githubusercontent.com/castdragon-hub/iss-tracker/main/install.sh | bash
#
# Run it as your normal user (it uses sudo). Running it again updates the tracker and keeps
# config.json, the queue and every log. Without a keyboard, set these instead of answering:
#   ISS_LAT, ISS_LON, ISS_ELEV (metres), WDGWARS_KEY, ISS_ADSB=yes|no, ISS_SCREEN=yes|no,
#   ISS_RECORD=yes|no (screen video of each pass; default yes with the screen)
# e.g.  curl -sSL .../install.sh | ISS_LAT=38.9 ISS_LON=-77.0 ISS_ADSB=yes bash
# Other options: ISS_DIR (default ~/iss_tracker), ISS_BRANCH (default main).

set -euo pipefail

REPO="https://github.com/castdragon-hub/iss-tracker.git"
BRANCH="${ISS_BRANCH:-main}"
DIR="${ISS_DIR:-$HOME/iss_tracker}"
USER_NAME="$(id -un)"

bold() { printf '\033[1m%s\033[0m\n' "$*"; }
step() { printf '\n\033[1;32m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33m%s\033[0m\n' "$*"; }
die()  { printf '\033[1;31mError: %s\033[0m\n' "$*" >&2; exit 1; }

# Prompts read the keyboard (/dev/tty), so they work under `curl | bash` too.
TTY=""
if [ -t 0 ]; then TTY=/dev/stdin; elif { : </dev/tty; } 2>/dev/null; then TTY=/dev/tty; fi
ask() {   # ask "question" default -> echoes the answer
  local q="$1" def="${2:-}" a=""
  if [ -n "$TTY" ]; then
    read -r -p "$q${def:+ [$def]}: " a <"$TTY" || true
  fi
  echo "${a:-$def}"
}

# --------------------------------------------------------------------------- checks
[ "$(id -u)" -ne 0 ] || die "run this as your normal user (not root); it uses sudo where needed."
command -v sudo >/dev/null || die "sudo is needed."
command -v apt-get >/dev/null || die "this installer is for Raspberry Pi OS / Debian (apt)."
bold "ISS tracker installer: user $USER_NAME, folder $DIR"
sudo true || die "sudo failed (it needs your password, or a terminal to ask for it)."

# --------------------------------------------------------------------------- clock
# The Pi has no battery clock unless you add one; apt rejects package lists if the time is wrong.
step "Checking the clock"
for i in $(seq 1 24); do
  [ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null)" = yes ] && break
  if [ "$i" = 1 ]; then echo "Waiting for the clock to sync with the internet (up to 2 minutes)..."; fi
  sleep 5
done
echo "Time: $(date)  (synchronized: $(timedatectl show -p NTPSynchronized --value 2>/dev/null || echo unknown))"

# --------------------------------------------------------------------------- packages
step "Installing packages (rtl-sdr, direwolf, sox, ...)"
sudo apt-get update
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y git wget rtl-sdr alsa-utils sox direwolf python3-pip

# --------------------------------------------------------------------------- the tracker files
step "Getting the tracker"
RUNTIME_KEEP="config.json wdgwars_queue.json email_outbox.json iss.tle aprs_freqs.json sstv_notice.json beep.wav direwolf-sdr.conf passes aircraft"
if [ -d "$DIR/.git" ]; then
  git -C "$DIR" fetch --depth 1 origin "$BRANCH"
  git -C "$DIR" checkout -q -B "$BRANCH" FETCH_HEAD
  echo "Updated to $(git -C "$DIR" log -1 --format='%h %s')"
else
  TMP="$(mktemp -d)"
  git clone -q --depth 1 -b "$BRANCH" "$REPO" "$TMP/iss_tracker"
  if [ -d "$DIR" ]; then
    # An older copy that isn't a git checkout: keep its settings and data, replace the rest.
    BACKUP="$DIR.before-install-$(date +%Y%m%d-%H%M%S)"
    echo "Existing $DIR found; keeping a copy as $BACKUP"
    cp -a "$DIR" "$BACKUP"
    for f in $RUNTIME_KEEP; do
      if [ -e "$DIR/$f" ]; then cp -a "$DIR/$f" "$TMP/iss_tracker/"; fi
    done
    rm -rf "$DIR"
  fi
  mv "$TMP/iss_tracker" "$DIR"
  rm -rf "$TMP"
  echo "Installed $(git -C "$DIR" log -1 --format='%h %s')"
fi
chmod +x "$DIR/iss_tracker.py" "$DIR/iss"

step "Installing Python packages (skyfield, sstv)"
PIP_FLAG=""
python3 -m pip install --help 2>/dev/null | grep -q -- --break-system-packages && PIP_FLAG="--break-system-packages"
python3 -m pip install --user --upgrade $PIP_FLAG skyfield sstv

# --------------------------------------------------------------------------- config.json
CFG="$DIR/config.json"
if [ ! -f "$CFG" ]; then
  step "Your location (used to predict ISS passes)"
  echo "Decimal degrees, e.g. latitude 38.90, longitude -77.04 (west and south are negative)."
  echo "Find yours by long-pressing your home in Google Maps."
  LAT="${ISS_LAT:-$(ask 'Latitude')}"
  LON="${ISS_LON:-$(ask 'Longitude')}"
  ELEV="${ISS_ELEV:-$(ask 'Height above sea level in metres (a guess is fine)' 0)}"
  KEY="${WDGWARS_KEY-}"
  if [ -z "${WDGWARS_KEY+x}" ]; then
    echo
    echo "Optional: a WDG Wars API key (wdgwars.pl -> profile -> API keys) uploads the aircraft"
    echo "you hear to your WDG Wars profile. Press Enter to skip; you can add it later in config.json."
    KEY="$(ask 'WDG Wars API key')"
  fi
  python3 - "$DIR/config.example.json" "$CFG" "${LAT:-0}" "${LON:-0}" "${ELEV:-0}" "$KEY" <<'EOF'
import json, sys
src, dst, lat, lon, elev, key = sys.argv[1:]
c = json.load(open(src))
def num(v):
    try: return float(v)
    except ValueError: return 0.0
c["latitude"], c["longitude"], c["elevation_m"] = num(lat), num(lon), num(elev)
if key.strip():
    c["wdgwars"]["api_key"], c["wdgwars"]["enabled"] = key.strip(), True
json.dump(c, open(dst, "w"), indent=2)
EOF
  chmod 600 "$CFG"
  if python3 -c "import json,sys; c=json.load(open(sys.argv[1])); sys.exit(c['latitude']==0 and c['longitude']==0)" "$CFG"; then
    echo "Saved $CFG"
  else
    warn "No location set. Edit $CFG (latitude, longitude), then: sudo systemctl restart iss-tracker"
  fi
else
  step "Keeping your existing config.json"
  # Add settings that newer versions know about, without touching yours.
  python3 - "$DIR/config.example.json" "$CFG" <<'EOF'
import json, sys
ex, cur = json.load(open(sys.argv[1])), json.load(open(sys.argv[2]))
added = [k for k in ex if k not in cur]
for k in added: cur[k] = ex[k]
if added:
    json.dump(cur, open(sys.argv[2], "w"), indent=2); print("Added new settings:", ", ".join(added))
EOF
  chmod 600 "$CFG"   # it can hold an API key and an email app password
fi

# --------------------------------------------------------------------------- ADS-B (readsb)
ADSB="${ISS_ADSB:-}"
if [ -z "$ADSB" ]; then
  if systemctl cat readsb.service >/dev/null 2>&1; then ADSB=yes
  else ADSB="$(ask 'Log aircraft between passes (installs readsb + a live map)? yes/no' yes)"; fi
fi
case "$ADSB" in
  y|Y|yes|YES|Yes)
    step "Aircraft receiver (readsb + tar1090 map)"
    if ! systemctl cat readsb.service >/dev/null 2>&1; then
      sudo bash -c "$(wget -qO - https://github.com/wiedehopf/adsb-scripts/raw/master/readsb-install.sh)" \
        || warn "readsb install failed; aircraft logging stays off until it's installed."
    else
      echo "readsb is already installed."
    fi
    read -r LAT LON < <(python3 -c "import json,sys; c=json.load(open(sys.argv[1])); print(c['latitude'], c['longitude'])" "$CFG")
    if command -v readsb-set-location >/dev/null && [ "$LAT $LON" != "0.0 0.0" ] && [ "$LAT $LON" != "0 0" ]; then
      sudo readsb-set-location "$LAT" "$LON" >/dev/null && echo "readsb location set."
    fi
    ;;
  *)
    python3 - "$CFG" <<'EOF'
import json, sys
c = json.load(open(sys.argv[1])); c.setdefault("adsb", {})["enabled"] = False
json.dump(c, open(sys.argv[1], "w"), indent=2)
EOF
    echo "Aircraft logging off (set adsb.enabled in config.json to turn it on later)."
    ;;
esac

# --------------------------------------------------------------------------- ISS web page
# A live map page at http://<pi>/iss/ (any browser on your network). lighttpd serves it;
# the readsb/tar1090 install above already brings lighttpd, otherwise it's installed here.
step "ISS web page (http://<pi>/iss/)"
dpkg -s lighttpd >/dev/null 2>&1 || sudo DEBIAN_FRONTEND=noninteractive apt-get install -y lighttpd
sudo systemctl enable --now lighttpd >/dev/null 2>&1 || true
WEB=/var/www/html/iss
sudo mkdir -p "$WEB"
sudo cp -r "$DIR/screen/web/." "$WEB/"
sudo chown -R "$USER_NAME:" "$WEB"
chmod +x "$DIR/iss_web_export.py"
sed -e "s|User=pi|User=$USER_NAME|" -e "s|/home/pi/iss_tracker|$DIR|g" "$DIR/iss-web.service" \
  | sudo tee /etc/systemd/system/iss-web.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable iss-web >/dev/null 2>&1
sudo systemctl restart iss-web

# --------------------------------------------------------------------------- touchscreen / desktop
# Pis with a desktop: menu + desktop shortcuts for the ISS page and plane map, open one at login,
# and switch to the ISS page 2 minutes before each pass (back to the plane map after).
HAS_DESKTOP=no
if command -v chromium >/dev/null || command -v chromium-browser >/dev/null; then
  if [ -d /usr/share/xsessions ] || [ -d /usr/share/wayland-sessions ]; then HAS_DESKTOP=yes; fi
fi
SCREEN="${ISS_SCREEN:-}"
if [ -z "$SCREEN" ]; then
  if [ "$HAS_DESKTOP" = yes ]; then
    SCREEN="$(ask 'Show the ISS page (and plane map) on a screen attached to this Pi? yes/no' yes)"
  else SCREEN=no; fi
fi
case "$SCREEN" in
  y|Y|yes|YES|Yes)
    step "Screen: shortcuts, open at login, switch to the ISS page for passes"
    [ "$HAS_DESKTOP" = yes ] || warn "No desktop + Chromium found; installing the shortcuts anyway."
    BIN="$DIR/screen/bin"
    chmod +x "$BIN"/*
    HAVE_MAP=no; [ -d /usr/local/share/tar1090/html ] && HAVE_MAP=yes
    mkdir -p "$HOME/.local/share/applications" "$HOME/.config/autostart"
    DESK="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")"
    for f in iss-tracker plane-tracker; do
      [ "$f" = plane-tracker ] && [ "$HAVE_MAP" = no ] && continue
      sed "s|@BIN@|$BIN|" "$DIR/screen/desktop/$f.desktop" > "$HOME/.local/share/applications/$f.desktop"
      if [ -d "$DESK" ]; then
        cp "$HOME/.local/share/applications/$f.desktop" "$DESK/"
        chmod +x "$DESK/$f.desktop"
      fi
    done
    # what opens at login: the plane map if there is one (the ISS page takes over for passes),
    # otherwise the ISS page itself
    if [ "$HAVE_MAP" = yes ]; then
      HOME_SCREEN=plane-screen
      printf '[Desktop Entry]\nType=Application\nName=Screen auto-switch (ISS passes)\nExec=%s/screen-autoswitch\nNoDisplay=true\n' \
        "$BIN" > "$HOME/.config/autostart/screen-autoswitch.desktop"
    else
      HOME_SCREEN=iss-screen
      rm -f "$HOME/.config/autostart/screen-autoswitch.desktop"
    fi
    rm -f "$HOME/.config/autostart/plane-screen.desktop" "$HOME/.config/autostart/iss-screen.desktop"
    printf '[Desktop Entry]\nType=Application\nName=ISS screen at login\nExec=%s/%s\nNoDisplay=true\n' \
      "$BIN" "$HOME_SCREEN" > "$HOME/.config/autostart/$HOME_SCREEN.desktop"
    echo "At login: $HOME_SCREEN$([ "$HAVE_MAP" = yes ] && echo ', ISS page for each pass')."
    # video of the screen for every pass, saved in the pass folder (ISS_RECORD=no to skip)
    case "${ISS_RECORD:-yes}" in
      y|Y|yes|YES|Yes)
        sudo DEBIAN_FRONTEND=noninteractive apt-get install -y wf-recorder ffmpeg >/dev/null \
          || warn "wf-recorder/ffmpeg install failed; pass videos stay off."
        printf '[Desktop Entry]\nType=Application\nName=ISS pass screen recorder\nExec=%s/pass-recorder\nNoDisplay=true\n' \
          "$BIN" > "$HOME/.config/autostart/pass-recorder.desktop"
        echo "Each pass is recorded to passes/ISS_<time>_<mode>/ISS_<time>_screen.mp4"
        ;;
      *) rm -f "$HOME/.config/autostart/pass-recorder.desktop";;
    esac
    ;;
  *) echo "No screen setup (run again with ISS_SCREEN=yes to add it).";;
esac

# --------------------------------------------------------------------------- permissions
step "Permissions (radio, audio, Bluetooth beacon)"
sudo usermod -aG plugdev,audio,bluetooth "$USER_NAME"
SUDOERS="$(mktemp)"
cat >"$SUDOERS" <<EOF
$USER_NAME ALL=(root) NOPASSWD: /usr/bin/systemctl stop readsb, /usr/bin/systemctl start readsb
$USER_NAME ALL=(root) NOPASSWD: /usr/bin/btmgmt
EOF
if sudo visudo -cf "$SUDOERS" >/dev/null; then
  sudo install -m 440 "$SUDOERS" /etc/sudoers.d/iss-tracker
else
  warn "sudoers check failed; skipped (the beacon and ADS-B pause need it)."
fi
rm -f "$SUDOERS"
# Let rtl-sdr have the dongle if the DVB-T TV driver grabbed it.
sudo modprobe -r dvb_usb_rtl28xxu 2>/dev/null || true

# --------------------------------------------------------------------------- service + iss command
step "Starting the tracker service"
sudo ln -sfn "$DIR/iss" /usr/local/bin/iss
sed -e "s|User=pi|User=$USER_NAME|" -e "s|/home/pi/iss_tracker|$DIR|g" "$DIR/iss-tracker.service" \
  | sudo tee /etc/systemd/system/iss-tracker.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable iss-tracker >/dev/null 2>&1
sudo systemctl restart iss-tracker
sleep 8

# --------------------------------------------------------------------------- done
step "Done"
if systemctl is-active --quiet iss-tracker; then
  bold "The ISS tracker is running."
else
  warn "The service isn't running yet. See: journalctl -u iss-tracker -n 30"
fi
lsusb 2>/dev/null | grep -qiE "RTL28|Realtek.*2838" || warn "No RTL-SDR found on USB. Plug it in (the tracker picks it up)."
IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
cat <<EOF

  iss            status, next pass, packets heard
  iss log        live log
  iss push       send queued aircraft to WDG Wars now
  ISS page       http://$(hostname).local/iss/   (or http://${IP:-<pi-address>}/iss/)
  Plane map      http://$(hostname).local/tar1090   (or http://${IP:-<pi-address>}/tar1090)
  Settings       $CFG  (then: sudo systemctl restart iss-tracker)
  Update later   run this installer again

EOF
if id -nG "$USER_NAME" | grep -qw plugdev; then :; else
  warn "Log out and back in (or reboot) so the new group memberships apply."
fi
