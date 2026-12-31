# Changelog

## v1.1.0 (2026-12-30)

### Listen to every ISS channel

- **New mode `all`.** One RTL-SDR covers six ISS frequencies: the voice repeater on 437.800 MHz, packets on 437.825,
  SSTV on 437.550, crew voice and SSTV on 145.800, packets on 145.825 and the Russian service channel on 143.625.
  The three 70 cm channels are heard together, with regular looks at the others. See
  [Listening to everything](README.md#listening-to-everything).
- Each transmission is saved as its own recording. `levels.csv` keeps the strength of every channel, and
  `summary.json` says whether each signal drifted the way the ISS does or stayed put like something on the ground.
- The web page has a new "Signals heard" list, and the pass email lists the signals too.

### Also new

- `"beeps": false` turns off the pass and SSTV beeps, for a Pi with no speaker.
- The web page shows 12-hour times in the Pi's time zone, whatever the browser is set to.

### Fixed

- SSTV pictures are now decoded. Before this, the tracker called an `sstv` command that the installed package doesn't
  have, so no picture could ever be decoded.

### Tested, and not tested

- On two passes on 2026-12-30, signals on 437.800 MHz drifted the way the ISS does. They were weak and mostly hiss.
- Packets, voice and an SSTV picture were decoded or detected from test signals. This mode has not yet decoded a packet
  or a picture from the ISS itself.

### Updating

Run the [one-line installer](README.md#one-line-recommended) again. Your settings are kept, so to use the new mode set
`"mode": "all"` in `config.json`, then `sudo systemctl restart iss-tracker`.

## Before v1.1.0

Earlier versions had no numbers. They added, newest first:

- 2026-12-28: the SD-card installer no longer leaves `config.json` on the card.
- 2026-12-27: fixes for data lost after radio dropouts, a crash after power cuts, and custom folders.
- 2026-12-26: live radio waterfall; removal of the false centre signal that `rtl_fm` adds.
- 2026-12-21: ISS web page, touchscreen setup, and a screen video of every pass.
- 2026-12-09: email report after every pass, and the one-line installer.
- 2026-12-08: aircraft uploads to WDG Wars.
