#include <Fonts/FreeSansBold24pt7b.h>
#include <Fonts/FreeSans18pt7b.h>
#include <GxEPD2_3C.h>
#include <HTTPClient.h>
#include <WiFi.h>
#include <esp_sleep.h>

#include "secrets.h"

#define EPD_PWR 2
#define EPD_CS 5
#define EPD_DC 17
#define EPD_RST 16
#define EPD_BUSY 4

// Battery measurement: LaskaKit ESPink has a resistive divider on ADC.
// VERIFY ON YOUR BOARD: wrong pin/ratio → nonsense voltage. Comment out the
// whole block (or #undef BAT_ADC_PIN) if you have no divider; telemetry will
// then omit vbat.
#define BAT_ADC_PIN 34 // ADC1, typically GPIO34 - verify for your board revision
#define BAT_DIVIDER 1.769388 // Vbat = Vadc * BAT_DIVIDER

#define DEFAULT_SLEEP_SECONDS 1800UL // 30 min
#define MIN_SLEEP_SECONDS 60UL // 1 min
#define MAX_SLEEP_SECONDS 28800UL // 8 h — lets the server request a long night sleep

// Timeout for best-effort telemetry (connect + read).
#define TELEMETRY_TIMEOUT_MS 2500

// GxEPD2 gives up waiting for a full refresh of this panel after 25 s and returns
// as if it were done, while a 3-colour refresh nominally takes ~23 s and runs
// longer when cold or on a weak battery. Cutting the panel's power then aborts the
// refresh mid-waveform, which can leave the screen black. After refresh() we
// therefore keep waiting on BUSY ourselves, up to this long in total.
#define REFRESH_MAX_MS 90000UL

// Low battery: below LOW_BATTERY_V (read at rest, before WiFi) show a static
// "battery low" screen once, then only wake hourly to re-check the battery —
// no WiFi, no refresh. A refresh on a nearly empty cell risks a brownout
// mid-waveform. Normal operation resumes above LOW_BATTERY_CLEAR_V; the gap
// keeps the panel from flapping around the threshold.
#define LOW_BATTERY_V 3.40f
#define LOW_BATTERY_CLEAR_V 3.50f
#define LOW_BATTERY_CHECK_SECONDS 3600UL

// API endpoint paths, appended to SECRET_API_PREFIX (from secrets.h).
#define API_IMAGE_PATH "/api/v1/image.bin"
#define API_TELEMETRY_PATH "/api/v1/telemetry"

// GDEY116Z91: 960x640, 3-color (black/white/red), SSD1677
// Page buffer reduced to HEIGHT/4 — we stream via writeImage() and never use the
// internal paged buffer, saving ~38 kB of static RAM (otherwise DRAM overflows).
GxEPD2_3C<GxEPD2_1160c_GDEY116Z91, GxEPD2_1160c_GDEY116Z91::HEIGHT / 4> display(GxEPD2_1160c_GDEY116Z91(EPD_CS, EPD_DC, EPD_RST, EPD_BUSY));

// Rotate the rendered image 180° before writing it to the panel. Set to 1 when
// the frame is mounted upside down. The streaming writeImage() path ignores
// setRotation() (it never calls _rotate()), so we flip the pixel data ourselves.
#define ROTATE_180 1

// Native panel dimensions (writeImage always works in native orientation, ignoring rotation).
static const int16_t W = 960;
static const int16_t H = 640;
static const int STRIDE = W / 8; // 120 bytes per row
static const int STRIP_H = 80; // strip height (640 / 80 = 8 strips)

// Buffers for one strip (static → no allocation, no fragmentation).
uint8_t blackStrip[STRIDE * STRIP_H]; // 9600 B
uint8_t redStrip[STRIDE * STRIP_H]; // 9600 B

// Survives deep sleep (not a reset): whether the panel already shows the
// low-battery screen, so it is drawn once rather than on every wake.
RTC_DATA_ATTR bool lowBatteryShown = false;

// Whether the panel was powered and initialised this boot; goToSleep() only
// talks to it then (in low-battery checks it is never switched on).
static bool panelOn = false;

#if ROTATE_180
// Reverse the 8 bits of a byte (bit 0 <-> bit 7). This is the horizontal half of
// a 180° rotation; row/byte order is handled by reversing the array below.
static inline uint8_t reverseBits(uint8_t b)
{
    b = (uint8_t)(((b & 0xF0) >> 4) | ((b & 0x0F) << 4));
    b = (uint8_t)(((b & 0xCC) >> 2) | ((b & 0x33) << 2));
    b = (uint8_t)(((b & 0xAA) >> 1) | ((b & 0x55) << 1));
    return b;
}

// Rotate a 1-bpp strip 180° in place. With rows packed MSB-first and W a multiple
// of 8, this is: reverse the whole byte array (flips row order and byte-within-row
// order) + bit-reverse each byte (flips the 8 pixels within a byte).
static void rotate180(uint8_t* buf, size_t nb)
{
    for (size_t i = 0, j = nb - 1; i < j; ++i, --j) {
        uint8_t a = reverseBits(buf[i]);
        buf[i] = reverseBits(buf[j]);
        buf[j] = a;
    }
    if (nb & 1) // odd length: the middle byte still needs its bits flipped
        buf[nb / 2] = reverseBits(buf[nb / 2]);
}
#endif

// Result of fetching a frame: whether the full image was streamed and how long to sleep next.
struct FrameResult {
    bool imageOk = false; // full frame written to controller RAM (safe to refresh)
    bool haveSleep = false; // server provided a valid next-wakeup time
    uint32_t sleepSeconds = 0; // computed sleep duration (valid only when haveSleep)
};

/** @brief Connects to WiFi
 * @return true on success, false on timeout or credential error.
 */
bool connectWiFi(unsigned timeout_ms)
{
    Serial.printf("Connecting to WiFi \"%s\"", SECRET_WIFI_ESSID);
    WiFi.mode(WIFI_STA);
    WiFi.begin(SECRET_WIFI_ESSID, SECRET_WIFI_PASSWORD);

    unsigned long start = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - start < timeout_ms) {
        delay(250);
        Serial.print(".");
    }
    Serial.println();

    if (WiFi.status() == WL_CONNECTED) {
        Serial.print("Connected, IP: ");
        Serial.println(WiFi.localIP());
        return true;
    }
    Serial.println("WiFi connection failed");
    return false;
}

/** @brief Reads exactly len bytes from the stream into buf, or fails on timeout.
 */
bool readFully(WiFiClient* s, uint8_t* buf, size_t len, uint32_t timeoutMs)
{
    size_t got = 0;
    unsigned long last = millis();
    while (got < len) {
        int n = s->read(buf + got, len - got);
        if (n > 0) {
            got += n;
            last = millis();
        } else {
            if (millis() - last > timeoutMs)
                return false;
            delay(2);
        }
    }
    return true;
}

/** Converts (y, m, d) to days since 1970-01-01 (Howard Hinnant, works for dates before 1970).
 */
static int64_t daysFromCivil(int y, unsigned m, unsigned d)
{
    y -= m <= 2;
    int64_t era = (y >= 0 ? y : y - 399) / 400;
    unsigned yoe = (unsigned)(y - era * 400);
    unsigned doy = (153 * (m + (m > 2 ? -3 : 9)) + 2) / 5 + d - 1;
    unsigned doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    return era * 146097 + (int64_t)doe - 719468;
}

/** @brief Parses an HTTP Date header (RFC 1123, always GMT) into a Unix epoch. Example: "Wed, 09 Jul 2026 12:00:00 GMT"
 */
static bool parseHttpDate(const char* s, time_t& out)
{
    if (!s || !*s)
        return false;
    static const char* months = "JanFebMarAprMayJunJulAugSepOctNovDec";
    char mon[4] = {0};
    int d, y, hh, mm, ss;
    // Skip weekday name and comma: "Www, dd Mon yyyy hh:mm:ss GMT"
    if (sscanf(s, "%*3s %d %3s %d %d:%d:%d", &d, mon, &y, &hh, &mm, &ss) != 6) {
        // Some servers include the comma — try that variant too.
        if (sscanf(s, "%*3s, %d %3s %d %d:%d:%d", &d, mon, &y, &hh, &mm, &ss) != 6)
            return false;
    }
    const char* p = strstr(months, mon);
    if (!p)
        return false;
    unsigned month = (p - months) / 3 + 1;
    out = (time_t)(daysFromCivil(y, month, d) * 86400LL + hh * 3600 + mm * 60 + ss);
    return true;
}

/**
 * Downloads the image in strips into controller RAM and computes next wakeup from headers.
 * Does NOT refresh! renderFrame() does that only on success. On error the old image stays.
 */
FrameResult fetchFrame(float vbat)
{
    FrameResult r;
    HTTPClient http;
    WiFiClient client;

    // Pass the battery voltage so the server can render it into the footer.
    String url = String(SECRET_API_PREFIX) + API_IMAGE_PATH;
    if (!isnan(vbat)) {
        char q[24];
        snprintf(q, sizeof(q), "?vbat=%.2f", vbat);
        url += q;
    }
    Serial.printf("GET %s\n", url.c_str());
    if (!http.begin(client, url)) {
        Serial.println("http.begin failed");
        return r;
    }

    // Collect these headers before HTTPClient discards them.
    const char* wantHeaders[] = {"X-Next-Wakeup", "Date"};
    http.collectHeaders(wantHeaders, 2);

    int code = http.GET();
    if (code != HTTP_CODE_OK) {
        Serial.printf("HTTP error: %d\n", code);
        http.end();
        return r;
    }

    // Next wakeup: X-Next-Wakeup is an absolute epoch; "now" comes from Date.
    // sleep = X-Next-Wakeup - Date. No NTP needed.
    String nw = http.header("X-Next-Wakeup");
    if (nw.length()) {
        time_t next = (time_t)strtoul(nw.c_str(), nullptr, 10);
        time_t now;
        if (parseHttpDate(http.header("Date").c_str(), now) && next > now) {
            r.haveSleep = true;
            r.sleepSeconds = (uint32_t)(next - now);
            Serial.printf("Server: next=%ld now=%ld -> sleep=%us\n", (long)next, (long)now, r.sleepSeconds);
        } else {
            Serial.println("X-Next-Wakeup present but Date unreadable / in the past");
        }
    }

    WiFiClient* stream = http.getStreamPtr();
    for (int y = 0; y < H; y += STRIP_H) {
        int sh = (H - y < STRIP_H) ? (H - y) : STRIP_H;
        size_t nb = (size_t)STRIDE * sh;

        if (!readFully(stream, blackStrip, nb, 5000) || !readFully(stream, redStrip, nb, 5000)) {
            Serial.printf("Timeout/short stream at strip y=%d\n", y);
            http.end();
            return r; // imageOk stays false → no refresh
        }

        // Write strip directly into controller RAM (not visible until refresh).
#if ROTATE_180
        // 180° rotation: flip the strip's pixels and place it at the mirrored
        // vertical position (top strip becomes bottom strip).
        rotate180(blackStrip, nb);
        rotate180(redStrip, nb);
        display.writeImage(blackStrip, redStrip, 0, H - y - sh, W, sh);
#else
        display.writeImage(blackStrip, redStrip, 0, y, W, sh);
#endif
    }
    http.end();

    r.imageOk = true;
    return r;
}

/** @brief Powers the panel and initialises the controller. */
void panelPowerOn()
{
    pinMode(EPD_PWR, OUTPUT);
    digitalWrite(EPD_PWR, HIGH); // power on e-paper
    delay(50);
    display.init(115200);
    display.setRotation(0); // irrelevant for writeImage (native 960x640)
    panelOn = true;
}

/**
 * Refreshes the panel from controller RAM and waits for it to finish.
 * GxEPD2's refresh() returns after at most 25 s even if the panel is still busy, so keep
 * waiting for BUSY to clear (up to REFRESH_MAX_MS) before anyone cuts the panel's power.
 * @param refreshMs set to how long the refresh took, BUSY included.
 * @return true if the panel finished within REFRESH_MAX_MS.
 */
bool refreshAndWait(uint32_t& refreshMs)
{
    unsigned long start = millis();
    display.refresh(false);
    while (digitalRead(EPD_BUSY) == HIGH && millis() - start < REFRESH_MAX_MS)
        delay(50);
    refreshMs = millis() - start;
    bool done = digitalRead(EPD_BUSY) != HIGH;
    Serial.printf("Refresh %s after %u ms\n", done ? "finished" : "STILL BUSY", (unsigned)refreshMs);
    return done;
}

/**
 * Refreshes a fetched frame. Called only when imageOk to avoid a partial image on screen.
 * @param refreshMs set to how long the refresh took (0 if none was issued).
 * @return true if the refresh was issued and finished.
 */
bool renderFrame(const FrameResult& r, uint32_t& refreshMs)
{
    refreshMs = 0;
    if (!r.imageOk)
        return false;
    return refreshAndWait(refreshMs);
}

/** @brief Prints text horizontally centred on the canvas at baseline y. */
static void printCentered(GFXcanvas1& c, const char* text, int16_t y)
{
    int16_t bx, by;
    uint16_t bw, bh;
    c.getTextBounds(text, 0, y, &bx, &by, &bw, &bh);
    c.setCursor((c.width() - (int16_t)bw) / 2 - bx, y);
    c.print(text);
}

/**
 * Draws the static low-battery screen locally (no network) and refreshes the panel.
 * Drawn on a full-frame 1-bpp canvas in the portrait design orientation; the canvas
 * rotation maps it onto the controller the same way the server's frames end up
 * (rotated 90° clockwise into native landscape, plus ROTATE_180).
 * @return true if the refresh finished.
 */
bool showLowBattery(float vbat, uint32_t& refreshMs)
{
    refreshMs = 0;
    GFXcanvas1 canvas(W, H); // 76.8 kB on the heap, freed on return
    if (!canvas.getBuffer()) {
        Serial.println("Low battery: canvas allocation failed");
        return false;
    }
    canvas.setRotation(ROTATE_180 ? 3 : 1); // portrait 640x960 drawing space
    canvas.fillScreen(1); // 1 = white in the black plane
    const int16_t cw = canvas.width(); // 640

    // Battery outline with a single sliver of charge left.
    const int16_t bw = 360, bh = 170, t = 12, x0 = (cw - bw) / 2, y0 = 260;
    for (int16_t i = 0; i < t; ++i)
        canvas.drawRect(x0 + i, y0 + i, bw - 2 * i, bh - 2 * i, 0);
    canvas.fillRect(x0 + bw, y0 + bh / 2 - 35, 28, 70, 0); // terminal
    canvas.fillRect(x0 + t + 14, y0 + t + 14, 44, bh - 2 * (t + 14), 0); // last bar

    canvas.setTextColor(0);
    canvas.setFont(&FreeSansBold24pt7b);
    canvas.setTextSize(2);
    printCentered(canvas, "Battery low", 600);
    canvas.setFont(&FreeSans18pt7b);
    canvas.setTextSize(1);
    printCentered(canvas, "Please charge the panel", 680);
    if (!isnan(vbat)) {
        char v[16];
        snprintf(v, sizeof(v), "%.2f V", vbat);
        printCentered(canvas, v, 740);
    }

    // Stream to controller RAM strip by strip; the red plane stays empty (all 1).
    memset(redStrip, 0xFF, sizeof(redStrip));
    for (int y = 0; y < H; y += STRIP_H)
        display.writeImage(canvas.getBuffer() + (size_t)y * STRIDE, redStrip, 0, y, W, STRIP_H);
    return refreshAndWait(refreshMs);
}

/** @brief Reads battery voltage from ADC (calibrated mV → V via divider). Returns NAN if unavailable. */
float readBattery()
{
#ifdef BAT_ADC_PIN
    uint32_t mv = analogReadMilliVolts(BAT_ADC_PIN);
    return mv / 1000.0f * BAT_DIVIDER;
#else
    return NAN;
#endif
}

/** @brief Returns a wakeup reason string without needing to persist anything across sleep. */
const char* wakeReason()
{
    switch (esp_sleep_get_wakeup_cause()) {
    case ESP_SLEEP_WAKEUP_TIMER:
        return "timer";
    default:
        return "poweron"; // first boot / reset / battery disconnect
    }
}

/** @brief Why the chip last reset — tells a brownout or crash apart from a plain power-on. */
const char* resetReason()
{
    switch (esp_reset_reason()) {
    case ESP_RST_POWERON:
        return "poweron";
    case ESP_RST_EXT:
        return "ext";
    case ESP_RST_SW:
        return "sw";
    case ESP_RST_PANIC:
        return "panic";
    case ESP_RST_INT_WDT:
    case ESP_RST_TASK_WDT:
    case ESP_RST_WDT:
        return "watchdog";
    case ESP_RST_DEEPSLEEP:
        return "deepsleep";
    case ESP_RST_BROWNOUT:
        return "brownout";
    default:
        return "unknown";
    }
}

/** @brief Best-effort telemetry: POST JSON, short timeout, result ignored.
 *  @param sleepSeconds the sleep about to be taken — the interval until the next
 *         expected check-in, so the server can flag genuinely missed updates.
 *  @param retries number of extra fetch attempts beyond the first (0 = clean fetch).
 *  @param refreshMs how long the panel refresh took (0 = no refresh issued). */
void postTelemetry(bool renderOk, uint32_t sleepSeconds, int retries, float vbat, uint32_t refreshMs)
{
    char body[256];
    int len = snprintf(body, sizeof(body), "{\"rssi\":%d,\"heap\":%u,\"render_ok\":%s,\"wake\":\"%s\",\"reset\":\"%s\",\"sleep\":%u,\"retries\":%d,\"refresh_ms\":%u", WiFi.RSSI(), (unsigned)ESP.getFreeHeap(), renderOk ? "true" : "false", wakeReason(), resetReason(), (unsigned)sleepSeconds, retries, (unsigned)refreshMs);

    if (!isnan(vbat)) {
        len += snprintf(body + len, sizeof(body) - len, ",\"vbat\":%.2f", vbat);
    }
    len += snprintf(body + len, sizeof(body) - len, "}");

    HTTPClient http;
    WiFiClient client;
    http.setConnectTimeout(TELEMETRY_TIMEOUT_MS);
    http.setTimeout(TELEMETRY_TIMEOUT_MS);
    String url = String(SECRET_API_PREFIX) + API_TELEMETRY_PATH;
    if (!http.begin(client, url)) {
        Serial.println("Telemetry: http.begin failed (ignoring)");
        return;
    }
    http.addHeader("Content-Type", "application/json");
    int code = http.POST((uint8_t*)body, len);
    Serial.printf("Telemetry POST -> %d: %s\n", code, body);
    http.end();
}

/** @brief Disconnects WiFi, hibernates the display, cuts power, then enters deep sleep (timer wakeup). */
void goToSleep(uint32_t seconds)
{
    if (seconds < MIN_SLEEP_SECONDS)
        seconds = MIN_SLEEP_SECONDS;
    if (seconds > MAX_SLEEP_SECONDS)
        seconds = MAX_SLEEP_SECONDS;

    WiFi.disconnect(true);
    WiFi.mode(WIFI_OFF);
    if (panelOn) {
        display.hibernate();
        digitalWrite(EPD_PWR, LOW); // e-paper holds image without power
    }

    esp_sleep_enable_timer_wakeup((uint64_t)seconds * 1000000ULL);
    Serial.printf("Deep sleep for %u s...\n", seconds);
    Serial.flush();
    esp_deep_sleep_start(); // chip restarts on wakeup → execution resumes from setup()
}

void setup()
{
    Serial.begin(115200);

    // Read the battery first, at rest (panel and WiFi off), and reuse the reading
    // for the low-battery check, the image request and telemetry.
    float vbat = readBattery();

    bool lowBattery = !isnan(vbat) && vbat < (lowBatteryShown ? LOW_BATTERY_CLEAR_V : LOW_BATTERY_V);
    if (lowBattery) {
        Serial.printf("Battery low (%.2f V)\n", vbat);
        if (!lowBatteryShown) {
            // Show the screen once, and report it once so the reason the panel went
            // quiet is visible in telemetry; later wakes only re-check the battery.
            panelPowerOn();
            uint32_t refreshMs = 0;
            bool ok = showLowBattery(vbat, refreshMs);
            lowBatteryShown = ok;
            if (connectWiFi(15000))
                postTelemetry(ok, LOW_BATTERY_CHECK_SECONDS, 0, vbat, refreshMs);
        }
        goToSleep(LOW_BATTERY_CHECK_SECONDS);
    }
    lowBatteryShown = false;

    panelPowerOn();

    // Without WiFi we can do nothing, sleep and retry later.
    if (!connectWiFi(15000)) {
        goToSleep(DEFAULT_SLEEP_SECONDS);
    }

    // Fetch image + next wakeup from response headers. A fetch can fail on a
    // transient network hiccup or a short stream, so retry a couple of times
    // before giving up (up to 3 attempts total).
    FrameResult frame = fetchFrame(vbat);
    int retries = 0;
    for (; !frame.imageOk && retries < 2; retries++) {
        Serial.printf("Fetch failed, retry %d/2...\n", retries + 1);
        frame = fetchFrame(vbat);
    }

    // Render guarded so its outcome never blocks the sleep path.
    uint32_t refreshMs = 0;
    bool renderOk = renderFrame(frame, refreshMs);
    Serial.println(renderOk ? "Rendered." : "Fetch/render failed or refresh did not finish.");

    uint32_t sleepSecs = frame.haveSleep ? frame.sleepSeconds : DEFAULT_SLEEP_SECONDS;
    postTelemetry(renderOk, sleepSecs, retries, vbat, refreshMs);
    goToSleep(sleepSecs);
}

void loop(){}
