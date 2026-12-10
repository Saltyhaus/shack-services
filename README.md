# Shack Services

A red/amber/green board for the systemd services a ham shack runs on, plus the switch for which program owns the data radio.

<img src="docs/main.png" alt="Shack Services: the FT-991A and KX3 screens, HF USE and SETUP keys, amp and services" width="480"> <img src="docs/tune.png" alt="Tuning the FT-991A: TX lamp, PWR and SWR meters" width="480">

Built for a station where one radio (here an FT-991A) is shared by Mercury, a Reticulum HF modem (modem73) and WSJT-X/JS8Call, and only one of them can have it at a time.

It wears the same **console** look as [OffGrid Comms](https://github.com/Saltyhaus/offgrid-comms) and HBlinkX: each radio is a dark-glass screen with lamps along the top and its frequency as the big readout, the things you press are hardware keys that light along the top when they're on, and an LCD in the title bar shows how the services are, local and Z time, and an OFF / RX / TX lamp. Quiet until something's wrong.

## What it does

- **Services**: a light for each unit (running, starting, failed, stopped), how long it's been up, one-tap **restart**, and a **live log** that follows the journal. You get a desktop notification when one fails or stops, and again when it's back. The list is yours to edit.
- **Who has the radio**: MERCURY | PAT | MODEM73 | APPS. PAT lets Pat answer on Mercury for Winlink peer-to-peer, for a length of time you pick or until a time of day, then hands Mercury back by itself. Switching stops the others, makes sure the radio isn't transmitting, and warns you if HF mail is waiting in the outbox, since it goes out as soon as Mercury starts. This is the `shack-mode` script, which works on its own in a terminal too.
- **DATA / VOICE setups** for the FT-991A and KX3, through [radio-profile](https://github.com/Saltyhaus/radio-profile). It shows what will change before writing anything.
- **Radio screens**: the FT-991A and KX3 frequency and mode, read from rigctld, with lamps for TX, who has the radio (MERCURY / PAT / MODEM73 / APPS), Mercury's link (LINKED and the station, from the connector's events), the DATA/VOICE setup, mail waiting (MSG) and the amp.
- **Mercury live** (Mercury 1.9.28 and newer): during a link, two meters, how well AG7JC hears the station and how well the station says it hears AG7JC (`AG7JC HEARS` / `AG7JC-4 HEARS`), a `… HEARS US` lamp, and the speed and ARQ mode. Always: the sound card Mercury is on and the last transmission's peak and gain, plus warnings in plain words (Mercury's audio failed, the wrong sound card, TX audio clipping or very low, Mercury not reading the radio's frequency). It reads Mercury's own status websocket on this computer (`127.0.0.1:10000/websocket`) and sends Mercury nothing. With Mercury's busy detector on (`[channel] busy_detect = true` in mercury.ini) there's a CLEAR / BUSY lamp too.
- **TUNE** for each radio: type a frequency or pick a memory channel (the last frequencies tuned, with the SWR each got), and it sends a 10 W tone for 5-20 s so the antenna tuner can match, with PWR and SWR meters on the radio's screen while it runs. Power goes back to what it was afterwards, and the screen keeps a LAST TUNE line. See [Tune](#tune).
- **AMP row**: band, temperature, power and SWR from [DN-AUTO Monitor](https://github.com/Saltyhaus/dnauto-linux-monitor), when it's running.
- **HF CONTACT row**: who's called your [HF Contact](https://github.com/Saltyhaus/hf-contact) station in the last 24 hours. Amber means a message came in; green with "on the air with…" means someone's linked right now. Tap it to open your inbox.
- **One password dialog** for everything that needs sudo, asked every time and never stored.
- Closing the window keeps it watching in the background; menu › **Quit** stops it.

| Before a setup change | Password | Live log |
|---|---|---|
| ![Confirm KX3 setup](docs/setup-confirm.png) | ![Password dialog](docs/password.png) | ![Live journal](docs/live-log.png) |

## What you need

- Linux with systemd, GNOME (Wayland or X11), Python 3 with GTK 4 and libadwaita 1.4 or newer. With older ones it opens a plain Tk window instead.
- For the radio switch: the `shack-mode` script in this repo, `rigctld` for the radio, and Hamlib's `rigctl`.
- Optional: [radio-profile](https://github.com/Saltyhaus/radio-profile) for the DATA/VOICE rows, [DN-AUTO Monitor](https://github.com/Saltyhaus/dnauto-linux-monitor) for the AMP row.

## Install

```
git clone https://github.com/Saltyhaus/shack-services.git
cd shack-services
./install-gtk.sh "$PWD"
```

That installs the GTK packages, runs the tests, and adds **Shack Services** to the app grid, running from this folder, so `git pull` updates it. (Without an argument it copies itself to `~/shack-service-monitor` instead.)

The radio switch:

```
sudo install -m 755 shack-mode /usr/local/bin/shack-mode
shack-mode            # who has the radio right now
```

Open `shack-mode` and check the settings at the top before you use it. They're for my station, and you'll likely need to change them:

| Setting | Default |
|---|---|
| `RIG` | rigctld at `127.0.0.1:4532` |
| `CARD_NAME` | the radio's sound card, `CODEC` (the FT-991A's) |
| `SPOOL` | the outbox, `~/hf_spool/outgoing` |
| unit names | `mercury`, `mercury-connector`, `pat-listen` (system units), `modem73` (a user unit) |

### Pat mode (optional)

Mercury 1.9.24 and newer serve one program at a time. In MERCURY mode that's mercury-connector (HF mail, HF Contact echo tests and messages); PAT hands Mercury to [Pat](https://getpat.io) instead, listening for Winlink peer-to-peer connections, so another station can run `pat connect varahf:///YOURCALL`. While Pat answers, HF Contact guests and HF mail wait.

Pat needs to be set up for Mercury first: `varahf` pointing at Mercury's TNC (`127.0.0.1:8300`), with PTT left to Mercury. Then:

```
sudo install -m 644 systemd/pat-listen.service /etc/systemd/system/
sudo install -m 755 systemd/shack-pat-revert /usr/local/sbin/
sudo systemctl daemon-reload
shack-mode pat 2h        # or 90m, 1h30m, or a time like 21:00 (default 4h, at most 24h)
shack-mode mercury       # back early
```

- Check `User=` in `pat-listen.service`. Don't enable it: starting it is shack-mode's job, and boot means MERCURY.
- `pat-listen.service` has `Conflicts=mercury-connector.service`, so starting one stops the other. Nothing can leave both trying to use Mercury.
- The switch back is a one-off systemd timer (`shack-pat-revert.timer`) that runs `shack-pat-revert` as root, so no password is needed when it fires. Switching to any mode by hand cancels it, and pressing PAT again while Pat is on just moves the end time.
- Pat's own web page, for reading what arrived, is at `http://127.0.0.1:8081` on the shack computer only. It has no password, so it isn't put on the network.
- **Only one Pat may point at Mercury.** If you also run Pat's packaged `pat@<you>.service` (the everyday one on 8080), give it its own config with `varahf` aimed at nothing, or it grabs Mercury the moment Pat mode ends and the connector is locked out:

  ```
  # copy of your config with every modem that points at Mercury (varahf AND varafm) -> localhost:1, where nothing listens
  python3 -c 'import json,os;p=os.path.expanduser("~/.config/pat/");c=json.load(open(p+"config.json"));[v.__setitem__("addr","localhost:1") for v in c.values() if isinstance(v,dict) and str(v.get("addr","")).endswith(":8300")];json.dump(c,open(p+"config-telnet.json","w"),indent=2);os.chmod(p+"config-telnet.json",0o600)'
  sudo mkdir -p /etc/systemd/system/pat@$USER.service.d
  printf '[Service]\nExecStart=\nExecStart=/usr/bin/pat --config %s/.config/pat/config-telnet.json http\n' "$HOME" \
      | sudo tee /etc/systemd/system/pat@$USER.service.d/telnet-only.conf
  sudo systemctl daemon-reload && sudo systemctl restart pat@$USER
  ```

  Both Pats still share one mailbox. Change your Winlink password or callsign in both files. Check it worked: `journalctl -u mercury --since -5min | grep -c refused` should be 0 (Mercury logs every program it turns away).

### Watch (optional, recommended)

Mercury serves one program at a time, so if the wrong one gets there first, the station goes quietly off the air while the connector restarts over and over. `shack-watch` catches that:

- after every switch to MERCURY or PAT, and when Pat mode ends by itself, it waits up to 45 s for the right program (the connector, or `pat-listen`) to hold Mercury. If something else does, it says what, down to the service (`pat (pid 905747, pat@ag7jc.service)`), and pushes an alert to your phone
- a timer checks every 2 minutes and pushes once after 10 minutes off the air in MERCURY or PAT mode (Mercury down, the connector locked out, the wrong program holding it), and again when it's back
- `sudo shack-watch status` says who holds Mercury right now

```
sudo install -m 755 shack_watch.py /usr/local/sbin/shack-watch
sudo install -D -m 600 alerts.env.example /etc/shack-services/alerts.env      # then set NTFY_URL
sudo install -m 644 systemd/shack-watch.service systemd/shack-watch.timer /etc/systemd/system/
sudo install -D -m 644 systemd/mercury-connector.service.d/restart.conf /etc/systemd/system/mercury-connector.service.d/restart.conf
sudo install -m 755 systemd/shack-pat-revert /usr/local/sbin/
sudo systemctl daemon-reload && sudo systemctl enable --now shack-watch.timer
```

The alerts file can use the same ntfy topic as HF Contact alerts. It's root-only because the topic name is the secret. `restart.conf` slows the connector's restarts to every 30 s.

## Tune

**QSY + TUNE…** on a radio's card asks for a frequency (MHz) and how long, then:

1. refuses anything outside a US amateur band, or a radio that's already transmitting
2. **FT-991A**: stops Mercury (and the connector or Pat mode on it), since Mercury holds the radio's sound card, and starts the same units again after, waiting for Mercury to listen before starting what uses it
3. sets the frequency, DATA mode and 10 W, reads the power back, and won't key if the radio reports more than 15 W
4. starts the tone first and keys only once it's actually playing, so a busy sound card never leaves the radio keyed with nothing going out
5. puts the power back as it was, always, even after Ctrl-C, an error or a dropped SSH session. The FT-991A stays in DATA-USB on the new frequency; the KX3 goes back to its old mode

**KX3 and the amp:** the KX3 drives the amp, and 10 W in is close to a kilowatt out. The Tune button stays off until you tick "The amp is in STANDBY". If DN-AUTO Monitor is running, the tune also watches the amp's forward power and unkeys at once if it goes over 50 W. Its status updates every couple of seconds, so it's a backstop, not a replacement for STANDBY. If DN-AUTO Monitor isn't running, the dialog says there's no watchdog.

Only one tune runs on a radio at a time, whoever starts it, and the FT-991A won't tune while Mercury is linked with a station (the tune would cut the link). `--even-if-linked` overrides that from a terminal.

With Mercury's busy detector on, the FT-991A also won't tune **on Mercury's frequency** while the detector hears someone there, since the tone would key over them. Tuning on another frequency isn't held up (the detector only hears Mercury's). The tune dialog says so and has a "Tune here anyway" box for when you're at the radio and can hear it's clear; from a terminal it's `--even-if-busy`. This is in `radio_tune.py` itself, so HF Desk's TUNE gets the same rule. Reading Mercury's journal needs your user in the `adm` or `systemd-journal` group; if it can't be read, nothing is held up.

**From HBlinkX's HF Desk:** the TUNE key there asks radio-control-api on this computer, which runs `radio_tune.py ft991a <current frequency> --json`. FT-991A only (no one can check the amp from afar), and off until `/etc/radio-control-api.env` has `RADIO_TUNE=on` and `RADIO_TUNE_SCRIPT=` pointing at this file.

From a terminal, over SSH too:

```
python3 radio_tune.py ft991a 7.1065 --dry-run     # what it would do, keys nothing
python3 radio_tune.py ft991a 7.1065               # 10 s at 10 W
python3 radio_tune.py kx3 14.105 --secs 5
```

Sound devices, rigctld ports and tone level live at the top of `radio_tune.py`. To change them, use `~/.config/shack-services/tune.json` rather than editing the file, for example `{"kx3": {"device": "plughw:CARD=Device_1,DEV=0", "level": 0.2}}`. If ALC sits at full, lower `level`. If there's no power out, raise it, or check that the radio's DATA input is the USB/rear one.

## Your services

The first start writes `~/.config/shack-services/services.txt`, one unit per line, `#` for comments. Change it from menu › **Edit service list…**, for example:

```
rigctld.service
mercury.service
mercury-connector.service
# pat@youruser.service
```

## HF Contact alerts

`hf_alerts.py` watches mercury-connector's events file (`-e`) and tells you when a guest calls:

| | Desktop | Sound | Phone (ntfy) |
|---|---|---|---|
| Message | ✓ | their callsign in CW | ✓ |
| Echo test | ✓ | a short chirp | (off by default) |

```
cp hf-alerts.env.example ~/.config/hf-alerts/hf-alerts.env     # mkdir -p ~/.config/hf-alerts first
./hf_alerts.py --sinks                 # which sound output it will use
./hf_alerts.py --test message K1ABC    # try every channel once
```

Run it for good as a user service (edit the path in `ExecStart` if this folder isn't `~/github/shack-services`):

```
mkdir -p ~/.config/systemd/user && cp hf-alerts.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now hf-alerts
```

- **Phone:** install the ntfy app (it works without Google services) and subscribe to the topic in `NTFY_URL`. On ntfy.sh, anyone who knows a topic name can read it, so make it long and random, or run your own server.
- **The sound never goes to a radio.** A radio's USB sound card is its transmit audio, and a chirp there could key it through VOX. Outputs matching `RADIO_SINKS` are refused. `--sinks` shows which.
- **Quiet hours** (default 22–7): no sound; the notification and push still go.
- To make the HF CONTACT row open your HF dashboard instead of the incoming folder, put its address in `~/.config/shack-services/hf-inbox.url`.

## Good to know

- `shack-mode` runs as you and asks for sudo itself. Run it without `sudo`.
- While Mercury is stopped on purpose, `/run/shack-mode` says so (mode, since when, which units), and Shack Services shows those units as PAUSED instead of red. An outside monitor can read the same file to tell "paused" from "down". `/run` is cleared at boot, so a reboot means Mercury again.
- Old window: `SSM_UI=tk ./service_monitor_launcher.sh`
- Tests: `python3 -m unittest test_notifier test_shack_mode test_shack_mode_pat test_setup_row test_hf_row test_hf_alerts test_radio_tune test_shack_watch`

## License

GPL-3.0-or-later. 73 de AG7JC.
