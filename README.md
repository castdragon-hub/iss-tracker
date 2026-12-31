# ISS tracker for Ward Drive

A Raspberry Pi 5 + RTL-SDR station that listens to the International Space Station.

- Predicts ISS passes over your location, offline, and beeps a few minutes before one starts.
- When the ISS rises it tunes the RTL-SDR automatically (with Doppler correction), then logs, records or decodes
  what it hears until the station goes below the horizon. Each pass is saved as one zip file.
- Between passes it logs aircraft (ADS-B, 1090 MHz) with the same dongle, and can send them to
  [WDG Wars](https://wdgwars.pl) every 20 minutes or whenever you run `iss push`.
- Advertises its status over Bluetooth LE as **WD-ISS**, so a [The Murder](https://github.com/castdragon-hub/the-murder)
  hub shows it as a gold ISS crow, and writes a JSON status file for a local screen.
- Can listen to [every ISS channel an RTL-SDR can reach](#listening-to-everything) in one pass, and saves each
  transmission as its own recording.

Everything is receive only. In the US, no license is needed to listen; check the rules where you live.

**Latest version:** v1.1.0. See the [changelog](CHANGELOG.md) for what's new.

## Hardware

- Raspberry Pi 5 running Raspberry Pi OS (Bookworm or Trixie, 64-bit)
- RTL-SDR dongle (RTL2832U)
- An antenna for 2 m (145 MHz) and 70 cm (437 MHz), outdoors if you can. ISS signals are weak indoors.
  A simple 2 m vertical or V-dipole (about 50 cm per element) is much better than the dongle's stock whip.
- Optional: a speaker (the beep and the SSTV/voice audio), internet access (orbit data, package install)

## Install

### One line (recommended)

On a Raspberry Pi running Raspberry Pi OS, connected to the internet, logged in as your normal user:

```
curl -sSL https://raw.githubusercontent.com/castdragon-hub/iss-tracker/main/install.sh | bash
```

It asks for your location (and, optionally, a [WDG Wars](#wdg-wars-aircraft-uploads) API key), then installs
everything: packages, the tracker in `~/iss_tracker`, readsb with its live plane map, the sudoers lines for the
beacon and ADS-B, the `iss` command and the service, and the [ISS web page](#iss-web-page-and-touchscreen). On a Pi
with a desktop it also offers to put the ISS page and plane map on an attached screen. Plug in the RTL-SDR and it's running.

- **Update:** run the same line again. It keeps `config.json`, the WDG Wars queue and all logs, and adds any new
  settings.
- **No keyboard** (scripted install): give the answers as variables, e.g.
  `curl -sSL .../install.sh | ISS_LAT=38.9 ISS_LON=-77.0 ISS_ELEV=20 ISS_ADSB=yes bash`
  (also `ISS_SCREEN=yes|no`, `WDGWARS_KEY`, `ISS_DIR`, `ISS_BRANCH`).

The two methods below do the same by hand.

### A. On a Pi you can log into

```
git clone https://github.com/castdragon-hub/iss-tracker.git ~/iss_tracker
cd ~/iss_tracker
cp config.example.json config.json
chmod 600 config.json
nano config.json                     # set latitude, longitude, elevation_m (and operator, optional)

sudo apt update
sudo apt install rtl-sdr alsa-utils sox direwolf python3-pip
pip install skyfield sstv --break-system-packages
sudo ln -sfn ~/iss_tracker/iss /usr/local/bin/iss  # the status command (optional)
```

1. Plug in the RTL-SDR and check that it's found: `rtl_test` (Ctrl+C to stop). If it says the device is busy, run
   `sudo modprobe -r dvb_usb_rtl28xxu` or reboot.
2. Test it: `python3 iss_tracker.py`. It downloads the orbit data and prints the time of the next pass.
3. Run it on every boot. If your username isn't `pi`, change `pi` in `iss-tracker.service` first.
   ```
   sudo cp iss-tracker.service /etc/systemd/system/
   sudo systemctl enable --now iss-tracker
   ```
4. Optional extras: [aircraft between passes](#aircraft-between-passes-ads-b) and the
   [Bluetooth beacon](#bluetooth-beacon-wd-iss). Both need a sudoers line.

### B. Headless, from the SD card (no screen or keyboard)

This works on a Raspberry Pi OS card that already has a user (made with Raspberry Pi Imager or booted once). On the
next boot it installs everything, including Wi-Fi, SSH, packages, the ADS-B receiver and the sudoers lines.

1. Put the card in your computer. Copy this repository into the boot partition as a folder named `iss_tracker`
   (so `bootfs/iss_tracker/iss_tracker.py` exists).
2. In that folder:
   - `config.json`: copy `config.example.json` and set your latitude and longitude. The installer moves it to
     the Pi's home folder and deletes it from the card, because it can hold passwords.
   - `wifi.txt` (optional): copy `sd-install/wifi.txt.example` and fill it in. The SSID is case-sensitive. The file
     is deleted from the card once it's been applied.
   - `authorized_keys` (optional): your SSH public key(s), one per line, for password-less login.
3. Add this to the end of the single line in `bootfs/cmdline.txt`, with a space before it and no new line:
   ```
   systemd.run=/boot/firmware/iss_tracker/sd-install/setup.sh systemd.run_success_action=reboot systemd.run_failure_action=reboot systemd.unit=kernel-command-line.target
   ```
   Keep a copy of the original `cmdline.txt`. The installer removes this text again on its first run.
4. Put the card in the Pi and power it on. It boots briefly, sets things up, and reboots. When it's online it installs
   the packages, which takes 10 to 20 minutes. The green light blinks fast while it installs and switches to a
   double-pulse heartbeat when it's done.
5. Progress and errors go to `iss_tracker/setup.log` on the boot partition, so you can read it by putting the card
   back in your computer. If Wi-Fi doesn't connect, the log shows why every few minutes.

Then log in with `ssh <user>@<hostname>.local` (often `raspberrypi.local`) and run `iss`.

## Checking on it

```
iss            service health, radio found, next pass, APRS packets from recent passes
iss log        the tracker's live log (Ctrl+C to stop); watch it during a pass
iss packets    every APRS packet heard, all passes
iss push       send the queued aircraft to WDG Wars now
iss wdgwars    check your WDG Wars API key (uploads nothing)
```

Packets only come in while the ISS is overhead, usually a few passes a day of about 10 minutes each. Between passes,
`iss` shows `IDLE` with a countdown to the next pass. Times are shown in the Pi's time zone: set it with
`sudo timedatectl set-timezone America/New_York` (or your zone).

## Modes (set `mode` in config.json)

| Mode | Frequency | What you get |
|---|---|---|
| `all` | 437.800, 437.825 and 437.550 MHz together, with regular looks at 145.800, 145.825 and 143.625 MHz | Everything the ISS sends that an RTL-SDR can hear: the voice repeater, packets, crew voice and SSTV. Each transmission is saved as its own recording. See [Listening to everything](#listening-to-everything). |
| `aprs_auto` (default) | Whichever ISS APRS frequency is active | Five minutes before each pass it checks SatNOGS DB (an open database that tracks ARISS transmitter changes) for the active APRS frequency, then tunes to it. Offline, it uses the last answer it got, or both frequencies split across the pass if it has never checked. |
| `aprs_both` | 437.825 MHz for the first half of the pass, then 145.825 MHz | `packets.csv`, with every decoded APRS packet stamped with the UTC time, frequency, where the ISS was and your location. The `via_iss` column marks packets relayed through the ISS (RS0ISS / ARISS). |
| `aprs_uhf` | 437.825 MHz | The same, UHF only. ARISS moved APRS here while the VHF radio is out of service. |
| `aprs_vhf` | 145.825 MHz | The same, VHF only. The usual frequency once the VHF radio is back. |
| `sstv` | 145.800 MHz | Records the pass, then decodes the slow-scan TV pictures to `sstv_<MHz>_*.png`. Use it during ARISS SSTV events (see ariss.org). |
| `voice` | 145.800 MHz | Plays the audio and records it. |

Apart from `all`, each mode listens on one frequency at a time, so `aprs_both` splits each pass in half.
Once you know which frequency the ISS is using, set that mode to hear the whole pass.

### Listening to everything

With `"mode": "all"`, `iss_monitor.py` takes in 960 kHz at once, enough for all the 70 cm channels together. About
once a minute it spends a few seconds on 2 m (145.800, 145.825) or on the Russian service channel (143.625). When it
hears something it stays until that's over. Doppler is corrected in software, so there are no retuning gaps.

- `recording_<MHz>_<nn>.wav`: one file per transmission, instead of one of the whole pass.
- `packets.csv`: packets from both packet channels.
- `levels.csv`: how strong each channel was, every second it was listened to.
- `summary.json` lists the `signals`. `origin` is `iss` when a signal drifted the way the ISS does, `local` when it
  stayed put like something on the ground, and `unknown` when it was too short to tell.

To turn it on, set `"mode": "all"` in `config.json`, then `sudo systemctl restart iss-tracker`.

**What to expect:** the ISS often sends nothing, and its radios can be switched off for spacewalks. With a simple
antenna the voice repeater can be mostly hiss. If several passes are silent, check the
[ARISS status page](https://www.ariss.org/current-status-of-iss-stations.html) and
[AMSAT's reports](https://www.amsat.org/status/) before blaming your station.

An RTL-SDR can't reach the ISS downlinks above about 1.7 GHz (Ham TV on 2395 MHz, the main data links).

## What a saved pass looks like

```
passes/ISS_20261208_2241Z_aprs.zip
  summary.json    pass times (UTC), max elevation, your location, packet counts, image names
  packets.csv     decoded packets (aprs mode)
  sstv_*.png      decoded pictures (sstv and all modes)
  recording_*.wav the raw audio of the pass in numbered pieces (a new one at each Doppler retune or radio restart)
```

`summary.json` and `packets.csv` include your latitude/longitude and the `operator` name from config.json. Keep
that in mind before you share them.

## Settings

| Setting | What it does |
|---|---|
| `latitude`, `longitude`, `elevation_m` | Your location. Required. The tracker won't start at 0, 0. |
| `operator` | Optional name or callsign written into each pass summary. |
| `alert_minutes` | How early the beep warning goes off. |
| `beeps` | Beep before a pass and for SSTV notices. Set to `false` if the Pi has no speaker. |
| `min_elevation_deg` | Ignores passes lower than this. Low passes are mostly blocked by trees and hills. |
| `tle_max_age_hours` | How often to refresh the orbit data when online. |
| `radio.gain` | RTL-SDR gain. Turn it down if strong nearby transmitters swamp it. |
| `radio.squelch` | Voice mode only. 0 = always open; 50 to 150 mutes the hiss. |
| `radio.play_audio` | Play SSTV/voice audio through the speaker while recording. |
| `keep_recordings` | Set to false to delete the WAV after packets or a picture were decoded, to save space. |
| `doppler_correction`, `doppler_step_hz` | APRS retuning, see below. |
| `waterfall` | Live radio waterfall on the [ISS web page](#iss-web-page-and-touchscreen) during a pass (default true). It also removes a false centre signal that `rtl_fm` adds, which hides weak packets, so leave it on. |
| `hooks.before_pass` / `after_pass` | Commands to run when the RTL-SDR is taken over and handed back, if something else uses it, e.g. `sudo systemctl stop my-scanner`. |
| `bluetooth_beacon`, `beacon_name` | The WD-ISS beacon (name up to 8 characters). |
| `sstv_event_alerts`, `sstv_check_hours` | SSTV event alerts, see below. |
| `adsb.*` | Aircraft logging between passes. |
| `wdgwars.*` | Aircraft uploads to WDG Wars, see below. |

Restart after editing: `sudo systemctl restart iss-tracker`.

## Doppler correction (APRS modes)

As the ISS flies over, its signal drifts by up to about ±3.5 kHz on 145 MHz and ±10 kHz on 437 MHz.
In the APRS modes the tracker works out the drift every second and retunes whenever it has
moved by `doppler_step_hz` (3 kHz by default). Each retune makes a gap of about a second, which is
why the recording is split into numbered files. Every packet in `packets.csv` records the
correction that was applied (`doppler_correction_hz`). SSTV and voice don't retune, so their
recording stays as one continuous file. FM covers their smaller drift.

## Aircraft between passes (ADS-B)

When no ISS pass is happening, the RTL-SDR listens to aircraft on 1090 MHz. The tracker stops
the aircraft receiver a moment before each pass and starts it again when the pass ends. Each
aircraft heard goes into `aircraft/aircraft_<date>.csv` (callsign, ICAO code, position,
altitude, speed, signal strength), at most once a minute per aircraft. The status file shows
`aircraft_now` and `aircraft_today`.

Setup (once; the headless installer does this for you):

```
# install readsb, the aircraft decoder (it runs as its own service)
sudo bash -c "$(wget -O - https://github.com/wiedehopf/adsb-scripts/raw/master/readsb-install.sh)"
sudo readsb-set-location <latitude> <longitude>

# let the tracker stop/start it around ISS passes without a password (replace pi with your user)
echo 'pi ALL=(root) NOPASSWD: /usr/bin/systemctl stop readsb, /usr/bin/systemctl start readsb' | sudo tee /etc/sudoers.d/iss-adsb
```

To check that it's hearing planes, open `http://<pi-address>/tar1090` in a browser on the same network.
Set `adsb.enabled` to false to turn it off.

## WDG Wars (aircraft uploads)

[WDG Wars](https://wdgwars.pl) counts the aircraft you hear on your profile (Plane Spotter, Plane Hunter and Sky
Watcher badges). The tracker keeps every aircraft readsb reports with a position in a queue file
(`wdgwars_queue.json`). The queue is kept on disk, so it survives reboots and grows for as long as the Pi is
offline.

1. Log in at wdgwars.pl and copy the API key from your profile.
2. In `config.json`:
   ```
   "wdgwars": {
     "enabled": true,
     "api_key": "<your 64-character key>",
     "upload_minutes": 20,
     "resend_hours": 24
   }
   ```
   `config.json` is ignored by git, so the key stays on the Pi.
3. `sudo systemctl restart iss-tracker`, then `iss wdgwars` to check the key. This uploads nothing.

The queue is sent every `upload_minutes` (set it to 0 to send only by hand). Run `iss push` to send it now and see
the result. `iss` shows how many aircraft are queued and how the last upload went. Each aircraft is sent once,
with its first position, and isn't queued again for `resend_hours`. Aircraft without a position, and non-ICAO
(TIS-B, `~`) addresses, are skipped.

Uploads use WDG Wars' signed JSON API (`POST https://wdgwars.pl/endpoint/upload/`, `X-API-Key` header, HMAC-SHA256
over the nonce and payload), in batches of 500. A busy server (429) or an offline Pi keeps the queue for the next
try. ISS APRS packets are not sent; WDG Wars has no category for them.

## Email after each pass

The tracker can email you a report after every pass: start and end time, peak elevation, every packet heard
(written out in the message), and `packets.csv`, `summary.json` and any SSTV pictures attached. Reports are queued
in `email_outbox.json` and sent when the Pi is online, so passes heard in the car arrive once it's back on Wi-Fi.

1. Make a Gmail app password: Google Account → Security → 2-Step Verification (must be on) → App passwords.
2. In `config.json`:
   ```
   "email": {
     "enabled": true,
     "username": "you@gmail.com",
     "app_password": "abcd efgh ijkl mnop",
     "to": "",
     "only_when_packets_heard": false,
     "attach_audio": false
   }
   ```
   `to` defaults to `username`. Set `only_when_packets_heard` to skip empty passes. `attach_audio` attaches the
   pass recordings, up to about 20 MB in total (a 10-minute pass is usually larger than that).
   Other mail providers: set `smtp_host` and `smtp_port` (SSL, usually 465).
3. `sudo systemctl restart iss-tracker`, then `iss email` to send the latest pass as a test.

## Bluetooth beacon (WD-ISS)

The Pi advertises itself over Bluetooth LE as **WD-ISS**. A [The Murder](https://github.com/castdragon-hub/the-murder)
hub shows it as a gold ISS crow, and any BLE scanner app (e.g. nRF Connect) can see it.

The beacon uses `btmgmt`, which needs root. Let the tracker run it without a password (the headless installer does
this for you; replace `pi` with your user):

```
echo 'pi ALL=(root) NOPASSWD: /usr/bin/btmgmt' | sudo tee /etc/sudoers.d/iss-beacon
```

It advertises from the Pi's fixed public Bluetooth address (the advert is flagged connectable, which is what makes
the kernel use that address). That way a hub sees one node that keeps its nickname, instead of a new random-address
node every time the countdown changes.

Manufacturer data (company ID `0xFFFF`), little-endian:

| Bytes | Field |
|---|---|
| 3 | `ISS` (magic) |
| 1 | version = 1 |
| 1 | state: bits 0-1 = 0 idle, 1 alert, 2 tracking, 3 processing; bit 7 = SSTV event notice |
| 2 | minutes until the next rise (0 while tracking, 0xFFFF unknown) |
| 1 | max elevation of the pass, degrees |
| 4 | frequency in kHz (e.g. 437825) |
| 2 | ISS packets heard this pass |

Reading it on an ESP32 (Arduino BLE), in the scan callback:

```cpp
std::string m = dev.getManufacturerData();
if (m.size() >= 16 && (uint8_t)m[0] == 0xFF && (uint8_t)m[1] == 0xFF &&
    m[2] == 'I' && m[3] == 'S' && m[4] == 'S') {
  uint8_t  state      = m[6] & 0x03;
  bool     sstvEvent  = m[6] & 0x80;
  uint16_t minsToRise = (uint8_t)m[7] | ((uint8_t)m[8] << 8);
  uint8_t  maxEl      = m[9];
  uint32_t freqKhz    = (uint8_t)m[10] | ((uint8_t)m[11] << 8) | ((uint8_t)m[12] << 16) | ((uint32_t)(uint8_t)m[13] << 24);
  uint16_t issPkts    = (uint8_t)m[14] | ((uint8_t)m[15] << 8);
}
```

Set `bluetooth_beacon` to false to turn it off.

## SSTV event alerts

Every 6 hours, when the Pi is online, it reads the ARISS
["current status of ISS stations"](https://www.ariss.org/current-status-of-iss-stations.html) page. If a sentence
there mentions SSTV **and** a date from yesterday to 30 days ahead (e.g. "December 18-20", "18th December",
"2026-12-18", "12/18"), the tracker beeps twice, logs the sentence, puts it in the status file (`sstv_notice`) and
sets the SSTV bit in the beacon. The page's standing "we schedule SSTV events periodically" line has no date, so it
doesn't trigger an alert. This is a text check, so treat the alert as a heads-up and read the announcement.

For the event, set `mode` to `sstv`. Some events use another frequency instead of 145.800. When that happens, use
mode `all` if it's one of its six channels, or change the `sstv` frequency in `MODE_FREQS` near the top of `iss_tracker.py`.

## ISS web page and touchscreen

The installer sets up a live page at `http://<pi>/iss/` that opens in any browser on your network: the ISS on a world
map with its ground track and the area it can hear, the next pass (with a sky-path view while it's up), the last
pass and the packets heard. `iss_web_export.py` (service `iss-web`) copies the tracker's status and pass history into
`/var/www/html/iss` every few seconds; the page draws the ISS position itself from the orbit data. Times are
shown in the Pi's time zone. Map tiles come from Esri, so the browser needs internet access.

**Radio waterfall:** while a pass is being recorded, a live waterfall opens under the map. It shows the radio signal
around the tuned frequency (24 kHz wide on 145 MHz, 48 kHz on 437 MHz), newest at the top. A grey line marks each
Doppler retune or frequency change. `waterfall_tap.py` makes it from the same samples as the recording: `rtl_fm` sends
raw I/Q, and the tap does the FM demodulation for the recorder and decoder. The data stays in RAM
(`/dev/shm/iss_waterfall.json`). Turn it off with `"waterfall": false`. A voice pass with squelch on has no waterfall.

**A screen on the Pi** (tested with a 5" 1024x600 HDMI touchscreen on a Pi 5 with the standard desktop): answer yes
to the screen question, or run the installer with `ISS_SCREEN=yes`. You get:

- **ISS Tracker** and **Plane Tracker** shortcuts on the desktop and in the menu (full-window Chromium app windows,
  with bigger text and icons on the plane map for touch).
- At login the plane map opens. Two minutes before each pass the ISS page takes over, and one minute after the pass
  the plane map comes back (`screen/bin/screen-autoswitch`). Without the plane map, the ISS page opens at login.
- **A video of every pass** (`screen/bin/pass-recorder`): the screen is recorded from 2 minutes before rise to
  1 minute after set, and the pass's radio recordings are added as the soundtrack, each at the moment it was heard.
  It's saved as `passes/ISS_<time>_<mode>/ISS_<time>_screen.mp4` (about 15 to 25 MB; it isn't added to the zip or the
  email). Uses wf-recorder, so it needs the standard Wayland desktop. Log: `passes/.screen_tmp/recorder.log`.
  Skip it with `ISS_RECORD=no`.

If taps land beside where you touch, add a `calibrationMatrix` for the touch device in `~/.config/labwc/rc.xml`.

## Status file (for a local screen)

The tracker writes `/tmp/iss_status.json` every few seconds. It includes `state`
(idle / alert / tracking / processing), `mode`, `frequency_mhz`, `iss_direction`,
`iss_elevation_deg`, `seconds_to_rise`, `seconds_to_set`, `max_elevation_deg`,
`packets_heard`, `iss_packets` while tracking, `last_pass` (the summary of the previous pass), `sstv_notice`,
`aircraft_now` and `aircraft_today`. Splash images for a 480x320 or 800x480 screen are in `assets/`.

## Troubleshooting

- **`apt` fails with "404 Not Found" or "Not live until …"**: the Pi's clock is wrong. The Pi has no battery-backed
  clock and starts from the last saved time until it reaches a time server. Wait a minute for
  `timedatectl` to show `System clock synchronized: yes`, then run `sudo apt update` again. The headless installer
  waits for this itself.
- **Headless install never gets online**: read `setup.log` on the boot partition. Check the SSID's capitalization,
  and that `COUNTRY=` is set (Raspberry Pi OS keeps Wi-Fi off until a country is set).
- **`iss` says the RTL-SDR is NOT FOUND**: check `lsusb` for `RTL2838`. Try another USB port or cable.
- **WD-ISS doesn't show up**: `journalctl -u iss-tracker | grep -i beacon`. "couldn't start" means the btmgmt
  sudoers line is missing. Check that Bluetooth is on: `bluetoothctl show`.
- **Tracker exits at start**: `journalctl -u iss-tracker -n 30`. Most often it's a missing or invalid `config.json`,
  or latitude/longitude still at 0, 0.

## Files

| File | What it is |
|---|---|
| `CHANGELOG.md` | What changed in each version |
| `install.sh` | One-line installer and updater |
| `iss_tracker.py` | The tracker |
| `config.example.json` | Settings template; copy to `config.json` (git ignores `config.json`) |
| `iss-tracker.service` | systemd unit |
| `iss` | The `iss` status command |
| `sd-install/` | Headless installer: `setup.sh` (first boot), `stage2.sh` (online part), `wifi.txt.example` |
| `assets/` | Splash images for a status screen |
| `iss_monitor.py` | Mode `all`: listens to every ISS channel and records what it hears |
| `waterfall_tap.py` | FM demodulation + live waterfall data during a pass |
| `iss_web_export.py`, `iss-web.service` | Feeds the ISS web page (`/var/www/html/iss`) |
| `screen/web/` | The ISS web page (Leaflet 1.9.4 and satellite.js 5.0.0 included in `lib/`) |
| `screen/bin/` | `iss-screen`, `plane-screen` (full-window pages), `kiosk`, `screen-autoswitch`, `pass-recorder` |
| `screen/desktop/` | Desktop / menu shortcut templates |

At runtime the tracker also writes `iss.tle`, `aprs_freqs.json`, `sstv_notice.json`, `wdgwars_queue.json`, `email_outbox.json`,
`passes/` and `aircraft/` next to itself (all ignored by git).

## Notes

- The ISS isn't always transmitting. APRS is the most reliable; SSTV and voice happen at scheduled events. Check
  [ariss.org](https://www.ariss.org) for which frequency is active.
- Direwolf is configured with no transmitter.
- Orbit data comes from [CelesTrak](https://celestrak.org), the active APRS frequency from
  [SatNOGS DB](https://db.satnogs.org), and ADS-B decoding from [readsb](https://github.com/wiedehopf/readsb).
  The WDG Wars upload format follows [Muninn](https://github.com/Yggdrasil-AI-labs/adsb-to-wdgwars) and
  [gungnir](https://github.com/Yggdrasil-AI-labs/gungnir).

## License

MIT. See [LICENSE](LICENSE).
