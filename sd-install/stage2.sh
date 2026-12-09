#!/bin/bash
# ISS tracker headless installer, stage 2 (installed by setup.sh as /usr/local/sbin/iss-tracker-setup).
# Runs as a service on normal boots until it succeeds, then disables itself.
# Exits non-zero on a failed step so systemd retries in 5 minutes.
#
# Status light while it runs: fast blink = installing, heartbeat (double pulse) = done.

LOG="${ISS_SETUP_LOG:-/var/log/iss-tracker-setup.log}"
[ -d "$(dirname "$LOG")" ] || LOG=/var/log/iss-tracker-setup.log
exec >>"$LOG" 2>&1
echo "=== stage 2  $(date -u '+%F %T UTC')"

U=$(getent passwd 1000 | cut -d: -f1)
H=$(getent passwd "$U" | cut -d: -f6)
DEST="$H/iss_tracker"

LED=/sys/class/leds/ACT; [ -d $LED ] || LED=/sys/class/leds/led0
led() { [ -d $LED ] || return 0; echo "$1" > $LED/trigger 2>/dev/null
        [ "$1" = timer ] && { echo 100 > $LED/delay_on; echo 100 > $LED/delay_off; } 2>/dev/null; }
led timer

# --- wait for internet, nudging Wi-Fi along and logging why it isn't connecting ---
echo "waiting for internet..."
NMF=/etc/NetworkManager/system-connections/iss-wifi.nmconnection
SSID=$( [ -f $NMF ] && sed -n 's/^ssid=//p' $NMF )
tries=0
until getent hosts deb.debian.org >/dev/null && getent hosts pypi.org >/dev/null; do
  if [ $((tries % 3)) -eq 0 ]; then
    rfkill unblock wifi 2>/dev/null
    nmcli radio wifi on 2>/dev/null
    [ -f $NMF ] && out=$(nmcli con up id "$(sed -n 's/^id=//p' $NMF)" 2>&1)
    if [ $((tries % 15)) -eq 0 ]; then
      echo "--- wifi check $(date -u '+%T') (try $tries)"
      rfkill list wifi 2>&1 | tr '\n' ' '; echo
      nmcli -t -f DEVICE,TYPE,STATE,CONNECTION dev status 2>&1
      if [ -n "$SSID" ]; then
        nmcli -t -f SSID,SIGNAL,SECURITY dev wifi list --rescan yes 2>&1 | grep -F -- "$SSID" \
          || echo "'$SSID' not visible in scan (names are case-sensitive)"
        echo "connect attempt: ${out:-n/a}"
      fi
    fi
  fi
  tries=$((tries + 1))
  sleep 20
done
echo "online  hostname=$(hostname)  ip=$(hostname -I)"

# --- the Pi has no RTC: wait for NTP, or apt rejects the package lists as "not live yet" ---
for i in $(seq 1 30); do
  [ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null)" = yes ] && break
  sleep 10
done
echo "clock: $(date -u '+%F %T UTC')  (NTP synchronized: $(timedatectl show -p NTPSynchronized --value 2>/dev/null))"

# --- packages ---
export DEBIAN_FRONTEND=noninteractive
apt-get update || { echo "apt-get update failed"; exit 1; }
apt-get install -y rtl-sdr alsa-utils sox direwolf python3-pip || { echo "apt install failed"; exit 1; }
sudo -u "$U" -H pip install --break-system-packages skyfield sstv || { echo "pip install failed"; exit 1; }
usermod -aG plugdev,audio,bluetooth "$U"

# --- ADS-B receiver between passes (README "Aircraft between passes"); not fatal if it fails ---
if ! systemctl cat readsb.service >/dev/null 2>&1; then
  echo "installing readsb..."
  bash -c "$(wget -qO - https://github.com/wiedehopf/adsb-scripts/raw/master/readsb-install.sh)" \
    || echo "WARNING: readsb install failed; aircraft logging stays off until it's installed"
fi
read -r LAT LON < <(python3 -c "import json,sys; c=json.load(open(sys.argv[1])); print(c['latitude'], c['longitude'])" \
                    "$DEST/config.json" 2>/dev/null)
if command -v readsb-set-location >/dev/null && [ -n "$LAT" ] && [ "$LAT $LON" != "0 0" ]; then
  readsb-set-location "$LAT" "$LON"
else
  echo "readsb location not set (set latitude/longitude in config.json, then: sudo readsb-set-location LAT LON)"
fi

# --- passwordless sudo for exactly the commands the tracker uses ---
cat > /tmp/iss-tracker.sudoers <<EOF
$U ALL=(root) NOPASSWD: /usr/bin/systemctl stop readsb, /usr/bin/systemctl start readsb
$U ALL=(root) NOPASSWD: /usr/bin/btmgmt
EOF
if visudo -cf /tmp/iss-tracker.sudoers; then
  install -m 440 /tmp/iss-tracker.sudoers /etc/sudoers.d/iss-tracker
else
  echo "WARNING: sudoers file failed validation, skipped"
fi
rm -f /tmp/iss-tracker.sudoers

# --- the tracker service, with the real username/home ---
sed -e "s|User=pi|User=$U|" -e "s|/home/pi|$H|g" "$DEST/iss-tracker.service" \
  > /etc/systemd/system/iss-tracker.service

# Let rtl-sdr have the dongle if the DVB-T driver already grabbed it.
modprobe -r dvb_usb_rtl28xxu 2>/dev/null

systemctl daemon-reload
systemctl enable iss-tracker
systemctl restart iss-tracker
systemctl disable iss-tracker-setup
led heartbeat
echo "stage 2 done: iss-tracker enabled and started"
sudo -u "$U" -H python3 -c "import skyfield, sstv; print('python deps OK')"
exit 0
