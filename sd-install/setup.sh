#!/bin/bash
# ISS tracker headless installer, stage 1 (see README: "Headless install from the SD card").
#
# Runs once from the kernel command line (cmdline.txt: systemd.run=...) in a minimal boot
# with no network. It:
#   * copies the tracker into the first user's home (~/iss_tracker)
#   * turns on SSH, and installs authorized_keys if you put one next to it
#   * sets up Wi-Fi from wifi.txt if present, then deletes wifi.txt
#   * installs the stage-2 service (stage2.sh), which needs internet
#   * removes itself from cmdline.txt; systemd then reboots the Pi
#
# Expected layout on the boot partition:
#   /boot/firmware/iss_tracker/            <- this repository
#   /boot/firmware/iss_tracker/sd-install/setup.sh
#   /boot/firmware/iss_tracker/config.json      (optional, your settings; deleted once copied)
#   /boot/firmware/iss_tracker/wifi.txt         (optional, see wifi.txt.example)
#   /boot/firmware/iss_tracker/authorized_keys  (optional, SSH public key(s))
# Can also be run by hand on a booted Pi:  sudo bash /boot/firmware/iss_tracker/sd-install/setup.sh

BOOT=/boot/firmware
[ -f "$BOOT/cmdline.txt" ] || BOOT=/boot
SRC="$(cd "$(dirname "$0")/.." && pwd)"
LOG="$SRC/setup.log"
exec >>"$LOG" 2>&1
echo "=== stage 1  $(date -u '+%F %T UTC')"

# One-shot: take ourselves off the kernel command line before anything else.
sed -i -e 's| systemd\.run=[^ ]*||' \
       -e 's| systemd\.run_success_action=[^ ]*||' \
       -e 's| systemd\.run_failure_action=[^ ]*||' \
       -e 's| systemd\.unit=kernel-command-line\.target||' "$BOOT/cmdline.txt"
echo "cmdline.txt now: $(cat "$BOOT/cmdline.txt")"

U=$(getent passwd 1000 | cut -d: -f1)
if [ -z "$U" ]; then
  echo "ERROR: no user with UID 1000. Boot the Pi normally, create the user, then run:"
  echo "  sudo bash $SRC/sd-install/setup.sh && sudo reboot"
  exit 0
fi
H=$(getent passwd "$U" | cut -d: -f6)
DEST="$H/iss_tracker"
echo "user=$U home=$H"

# --- tracker files ---
mkdir -p "$DEST"
for f in iss iss_tracker.py waterfall_tap.py iss_monitor.py README.md iss-tracker.service config.example.json; do
  cp -f "$SRC/$f" "$DEST/$f"
done
[ -d "$SRC/assets" ] && cp -rf "$SRC/assets" "$DEST/"
# Keep an existing config.json (it may hold your edits). Otherwise use the one on the card,
# or the example (the tracker then waits for you to set latitude/longitude).
if [ ! -f "$DEST/config.json" ]; then
  if [ -f "$SRC/config.json" ]; then cp "$SRC/config.json" "$DEST/config.json"
  else cp "$SRC/config.example.json" "$DEST/config.json"; echo "WARNING: no config.json on the card; set latitude/longitude in $DEST/config.json"; fi
fi
chmod 755 "$DEST/iss_tracker.py" "$DEST/iss"
chmod 600 "$DEST/config.json"   # it can hold an API key and an email app password
chown -R "$U:$U" "$DEST"
# Anyone can read the card's boot partition, so don't leave a second copy of the settings there.
if [ -f "$SRC/config.json" ]; then
  if cmp -s "$SRC/config.json" "$DEST/config.json"; then
    sync   # the copy must be safely saved before the original goes
    shred -u "$SRC/config.json" 2>/dev/null || rm -f "$SRC/config.json"
    echo "config.json removed from the card (now in $DEST)"
  else
    echo "WARNING: config.json on the card differs from $DEST/config.json, which was kept. Delete the card's copy if it holds a password."
  fi
fi
ln -sfn "$DEST/iss" /usr/local/bin/iss

# --- SSH: enable the server; install keys if provided ---
mkdir -p /etc/systemd/system/multi-user.target.wants
for u in ssh.service sshd.service; do
  [ -f "/lib/systemd/system/$u" ] && ln -sf "/lib/systemd/system/$u" "/etc/systemd/system/multi-user.target.wants/ssh.service" && break
done
if [ -f "$SRC/authorized_keys" ]; then
  install -d -m 700 -o "$U" -g "$U" "$H/.ssh"
  touch "$H/.ssh/authorized_keys"
  tr -d '\r' < "$SRC/authorized_keys" | while IFS= read -r key; do
    [ -n "$key" ] && ! grep -qxF "$key" "$H/.ssh/authorized_keys" && echo "$key" >> "$H/.ssh/authorized_keys"
  done
  chmod 600 "$H/.ssh/authorized_keys"; chown "$U:$U" "$H/.ssh/authorized_keys"
  echo "ssh key(s) installed for $U"
fi

# --- Wi-Fi from wifi.txt (SSID=, PASSWORD=, COUNTRY=), then delete the file ---
if [ -f "$SRC/wifi.txt" ]; then
  tr -d '\r' < "$SRC/wifi.txt" > /tmp/wifi.txt
  SSID=$(sed -n 's/^SSID=//p' /tmp/wifi.txt | head -1)
  PSK=$(sed -n 's/^PASSWORD=//p' /tmp/wifi.txt | head -1)
  CC=$(sed -n 's/^COUNTRY=//p' /tmp/wifi.txt | head -1 | tr a-z A-Z)
  if [ -n "$SSID" ]; then
    NMF="/etc/NetworkManager/system-connections/iss-wifi.nmconnection"
    mkdir -p /etc/NetworkManager/system-connections
    {
      echo "[connection]"; echo "id=$SSID"; echo "uuid=$(cat /proc/sys/kernel/random/uuid)"
      echo "type=wifi"; echo "autoconnect=true"; echo
      echo "[wifi]"; echo "mode=infrastructure"; echo "ssid=$SSID"; echo
      if [ -n "$PSK" ]; then
        echo "[wifi-security]"; echo "key-mgmt=wpa-psk"; echo "psk=${PSK//\\/\\\\}"; echo
      fi
      echo "[ipv4]"; echo "method=auto"; echo; echo "[ipv6]"; echo "method=auto"
    } > "$NMF"
    chmod 600 "$NMF"
    echo "wifi configured for '$SSID'"
  fi
  if [ -n "$CC" ]; then
    if grep -q 'cfg80211.ieee80211_regdom=' "$BOOT/cmdline.txt"; then
      sed -i "s/cfg80211\.ieee80211_regdom=[A-Z]*/cfg80211.ieee80211_regdom=$CC/" "$BOOT/cmdline.txt"
    else
      sed -i "1 s/\$/ cfg80211.ieee80211_regdom=$CC/" "$BOOT/cmdline.txt"
    fi
  fi
  # Raspberry Pi OS keeps Wi-Fi blocked until a country is set; unblock it in both places.
  for f in /var/lib/systemd/rfkill/*:wlan; do [ -e "$f" ] && echo 0 > "$f"; done
  NMS=/var/lib/NetworkManager/NetworkManager.state
  if [ -f "$NMS" ]; then sed -i 's/^WirelessEnabled=.*/WirelessEnabled=true/' "$NMS"
  else mkdir -p "${NMS%/*}"; printf '[main]\nNetworkingEnabled=true\nWirelessEnabled=true\nWWANEnabled=true\n' > "$NMS"; fi
  rm -f /tmp/wifi.txt; shred -u "$SRC/wifi.txt" 2>/dev/null || rm -f "$SRC/wifi.txt"
fi
echo "hostname: $(cat /etc/hostname)"

# --- stage 2: runs on normal boots until the online part succeeds ---
install -m 755 "$SRC/sd-install/stage2.sh" /usr/local/sbin/iss-tracker-setup
cat > /etc/systemd/system/iss-tracker-setup.service <<EOF
[Unit]
Description=ISS tracker first-time setup (installs packages once online)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
Environment=ISS_SETUP_LOG=$LOG
ExecStart=/usr/local/sbin/iss-tracker-setup
Restart=on-failure
RestartSec=300

[Install]
WantedBy=multi-user.target
EOF
ln -sf /etc/systemd/system/iss-tracker-setup.service /etc/systemd/system/multi-user.target.wants/iss-tracker-setup.service

sync
echo "stage 1 done; rebooting into normal mode"
exit 0
