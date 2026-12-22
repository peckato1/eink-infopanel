# ESP E-Paper Dashboard

A self-hosted dashboard for a **LaskaKit ESPink** (ESP32) driving a **GDEY116Z91** 960×640 three-colour e-paper display.
The ESP32 wakes up on a schedule, fetches a pre-rendered bitmap from the server, displays it, and goes back to deep sleep until the next server-supplied wake-up time.

```
┌─────────────────────┐          HTTP          ┌──────────────────────┐
│  server/            │  ◄────────────────────  │  esp-controller/     │
│  Flask + Pillow     │   GET /api/v1/image.bin │  ESP32 + GxEPD2      │
│  calendar + weather │  ─────────────────────► │  GDEY116Z91 e-paper  │
└─────────────────────┘   X-Next-Wakeup header  └──────────────────────┘
```

The server renders a portrait dashboard (calendar, weather, sun times) onto a 640×960 canvas, rotates it into the panel's native 960×640, and packs it into a 153 600 B binary frame.
The firmware streams that frame to the display controller in strips, then enters deep sleep until the server-supplied wake-up timestamp.

## Repository layout

```
esp/
├── server/            Python server (Flask) — rendering + HTTP API
├── esp-controller/    Arduino/PlatformIO firmware
└── docs/
    └── frame-format.md  Wire format spec (bitmap encoding, HTTP headers)
```

## Hardware

| Component | Detail |
|-----------|--------|
| MCU board | LaskaKit ESPink (ESP32-WROOM-32) |
| Display   | GDEY116Z91 — 960×640, 3-colour (black / white / red), SSD1677 |
| Battery   | LiPo via resistive divider on GPIO 34 (`BAT_DIVIDER = 2.0`); optional, verify on your board |

### Pin mapping (firmware)

| Signal  | GPIO |
|---------|------|
| EPD_PWR | 2    |
| EPD_CS  | 5    |
| EPD_DC  | 17   |
| EPD_RST | 16   |
| EPD_BUSY| 4    |
| BAT_ADC | 34   |

## Quick start

### 1. Server

Requires [uv](https://docs.astral.sh/uv/).

```sh
cd server/
uv sync --extra dev     # create .venv and install all deps
cp config.example.toml config.toml
$EDITOR config.toml     # fill in calendars, VictoriaMetrics, etc.
uv run flask --app wsgi:app --debug run --host 0.0.0.0 --port 8080
```

Open `http://localhost:8080/api/v1/preview` in a browser to see the current rendering as a PNG.

### 2. Firmware

Requires the [PlatformIO CLI](https://docs.platformio.org/en/latest/core/installation/) or the [PlatformIO IDE extension](https://platformio.org/install/ide?install=vscode) for VS Code.

```sh
cd esp-controller/
cp src/secrets.h.example src/secrets.h
$EDITOR src/secrets.h        # fill in WiFi credentials and server URLs
pio run -t upload            # compile and flash over USB
```

On LaskaKit ESPink you may need to hold the BOOT button during the upload if the board doesn't enter flashing mode automatically.
The `reset.py` script handles the reset sequence on boards that support it.

---

# Server

Flask server that renders a weather + calendar dashboard as a packed bitmap and serves it over HTTP to the firmware client.
The firmware fetches `/api/v1/image.bin` on every wake-up, streams the bitmap to the display, then sleeps until the next scheduled refresh.

## Configuration

All settings, secrets, and deployment-specific values live in **`config.toml`** (gitignored).
`config.example.toml` documents every option with inline comments.
A missing file is fine, the server starts with development defaults and placeholder data.

`DASHBOARD_CONFIG` overrides the path to the config file.

### Calendar feeds (ICS)

```toml
[[calendars]]
label = "P"          # single-character badge; omit for no badge
url = "https://calendar.google.com/calendar/ical/…/basic.ics"
```

### CalDAV (e.g. Fastmail)

```toml
[[caldav]]
url = "https://caldav.fastmail.com/"
username = "you@fastmail.com"
password = "app-password"          # use an app-specific password
[[caldav.calendars]]
name = "Personal"
label = "P"
```

### Live weather (VictoriaMetrics)

```toml
[victoriametrics]
url = "http://victoria.lan:8428"
temp_selector = 'ws90_temperature_celsius{id="15132"}'
rain_selector  = "ws90_rain_m"
```

### Wake policy

```toml
[wake]
interval_s  = 1800      # refresh every 30 min during the day
align       = true      # snap to :00/:30 instead of drifting
quiet_start = "23:00"   # sleep through quiet hours
quiet_end   = "06:00"
```

**`align = true`** snaps wake-ups to the `interval_s` grid measured from local midnight, so the schedule is fixed regardless of when the device last woke.
For `interval_s = 1800` the grid is 00:00, 00:30, 01:00, … and stays that way every day.
Any arbitrary interval works — e.g. `interval_s = 3333` produces a grid at 00:55:33, 01:51:06, 02:46:39, … with the last slot of the day at 23:08:45, after which the firmware wakes just after midnight and the grid resets.

**`align = false`** simply adds `interval_s` to the current time on each wake-up, so the schedule slowly drifts over time.

Either way the device never sleeps blindly past local midnight: if the next aligned slot would land after 00:00, the firmware is woken at 00:00:01 instead, so the day-based dashboard layout flips over promptly.

### Telemetry forwarding

```toml
[telemetry]
url    = "http://victoria.lan:8428"
device = "dashboard"
```

Exported metrics: `esp_rssi_dbm`, `esp_free_heap_bytes`, `esp_battery_volts`, `esp_render_ok`, `esp_wake_info{reason=…}`, `esp_reset_info{reason=…}` (`brownout`, `watchdog`, `panic`, …), `esp_refresh_seconds`, `esp_sleep_interval_seconds`, `esp_last_seen_seconds`.

## API

| Method | Path                   | Description                              |
|--------|------------------------|------------------------------------------|
| GET    | `/api/v1/image.bin`    | Packed frame for the firmware (`Content-Type: application/octet-stream`), with `X-Next-Wakeup` header (Unix timestamp) |
| GET    | `/api/v1/preview`      | Current rendering as PNG (for humans)    |
| POST   | `/api/v1/telemetry`    | Device telemetry sink (JSON body)        |
| GET    | `/api/v1/health`       | Health for uptime monitors: last fetch outcome of each live source; 503 on a lasting outage (see below) |

`/api/v1/health` never fetches or renders, so it answers instantly however often it is polled.
Each live source (VictoriaMetrics, CHMI meteogram and daily outlook, every ICS feed and CalDAV account) records the outcome of its real fetches during renders, and the endpoint reports those: `200 {"status": "ok"}` normally, `503 {"status": "degraded"}` once any source has kept failing for 3 hours, or fails without a single success since start.
A shorter failure keeps the 200 and shows only as that source's `"state": "error"` with `failing_since`; the panel is then using stale data.
The 3 hours run from the first to the latest failed attempt, so a single failure after quiet hours is tolerated (but failing both before and after them is an outage).
The state changes only at panel refreshes; sources not yet attempted since start show as `pending` and count as healthy.
Feeds are named by index (`ical[0]`, `caldav[0]`) and errors by exception type only, so no secret URL leaks.
The state is per process: run gunicorn with a single worker (the OpenRC defaults do).

## Tests

```sh
uv run pytest
```

## Production deployment

```sh
uv sync                             # install the locked deps, gunicorn included
uv run gunicorn wsgi:app -b 0.0.0.0:8080
```

Or point any WSGI server at the `app` object in `wsgi.py`.

### OpenRC service

`deploy/openrc/` ships an OpenRC init script that supervises gunicorn.
It assumes the repository lives at `/opt/esp-dashboard` (adjust `server_dir` in the conf.d file otherwise).

```sh
# 1. Install the project venv (the service runs .venv/bin/gunicorn directly)
cd /opt/esp-dashboard/server
uv sync

# 2. Create a dedicated system user that owns the checkout
addgroup --system dashboard
adduser  --system --no-create-home --ingroup dashboard dashboard
chown -R dashboard:dashboard /opt/esp-dashboard

# 3. Install the init script and its configuration
install -m 0755 deploy/openrc/dashboard       /etc/init.d/dashboard
install -m 0644 deploy/openrc/dashboard.confd /etc/conf.d/dashboard
$EDITOR /etc/conf.d/dashboard    # set server_dir, bind, user if the defaults don't fit

# 4. Enable and start
rc-update add dashboard default
rc-service dashboard start
```

Logs go to `/var/log/dashboard.log`; check status with `rc-service dashboard status`.
The service exports `DASHBOARD_CONFIG` pointing at `config_file` (default `server_dir/config.toml`), so the server finds its config regardless of the working directory.

## Grafana

The Grafana dashboard for the device telemetry (`esp-telemetry.json`, uid `esp-epaper-telemetry`) lives in the separate homelab Grafana repo under `home/dashboards/`, deployed by Grafana Git Sync — edit it there (or in the Grafana UI), not here.

---

# Firmware

Arduino/ESP32 firmware for the LaskaKit ESPink. On each wake-up the device:

1. Connects to WiFi
2. Fetches a packed bitmap from the dashboard server (`/api/v1/image.bin`)
3. Streams the image to the e-paper controller in strips
4. Posts a telemetry report to the server
5. Reads the `X-Next-Wakeup` response header and enters deep sleep until then

## Secrets

`secrets.h` is gitignored. The four constants to fill in:

```cpp
SECRET_WIFI_ESSID       // network name
SECRET_WIFI_PASSWORD    // WiFi password
SECRET_API_PREFIX       // http://<server-ip>:<port> — firmware appends /api/v1/…
```

## Serial monitor

```sh
pio device monitor         # 115200 baud; stack traces are decoded automatically
```

Crash dumps are decoded in place thanks to `monitor_filters = esp32_exception_decoder` in `platformio.ini`.

## Battery monitoring

`BAT_ADC_PIN 34` reads the battery voltage through a resistive divider.
`BAT_DIVIDER 2.0` must match the actual ratio on your board — if `esp_battery_volts` in the server telemetry looks wrong, measure the real divider and update the constant.
Comment out the `#define BAT_ADC_PIN` block entirely if your board has no divider.

The battery is read first on every wake, at rest (panel and WiFi still off).
Below `LOW_BATTERY_V` (3.40 V) the firmware draws a static "Battery low" screen locally, once, reports it in telemetry, and from then on only wakes hourly to re-check the battery — no WiFi, no refresh, since a refresh on a nearly empty cell risks a brownout mid-waveform that can leave the panel black.
Normal operation resumes above `LOW_BATTERY_CLEAR_V` (3.50 V); the gap keeps it from flapping around the threshold.

## Sleep and wake policy

The server's `X-Next-Wakeup` response header carries a Unix timestamp.
The firmware computes `sleep_seconds = next_wakeup - now` (clamped to `MIN_SLEEP_SECONDS`…`MAX_SLEEP_SECONDS`) and calls `esp_deep_sleep`.

If the header is absent or the fetch fails the device falls back to `DEFAULT_SLEEP_SECONDS` (1800 s).

## Libraries

| Library | Version |
|---------|---------|
| [GxEPD2](https://github.com/ZinggJM/GxEPD2) | ^1.5.9 |
| [Adafruit GFX](https://github.com/adafruit/Adafruit-GFX-Library) | ^1.11.9 |

---

## Frame format

See [`docs/frame-format.md`](docs/frame-format.md) for the binary frame encoding, HTTP headers, colour bit polarity, and reference Python packing code.
