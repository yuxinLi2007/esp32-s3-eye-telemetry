#include "button.h"
#include <string.h>
#include "config.h"
#include "uplink.h"

// 按下反馈：单闪。ack：两下慢闪；cancel：六下快闪。
// 两个图案在眼角余光里也能分辨：节奏比次数更易感知。
#define PRESS_ON_MS    120
#define ACK_ON_MS      250
#define ACK_OFF_MS     150
#define ACK_TIMES      2
#define CANCEL_ON_MS   60
#define CANCEL_OFF_MS  60
#define CANCEL_TIMES   6

// ---- 板端状态 ----
static SnapshotFn g_snap = nullptr;

static int  g_raw_last  = HIGH;
static int  g_stable   = HIGH;
static uint32_t g_change_ms = 0;
static uint32_t g_press_seq = 0;

struct Press {
    uint32_t seq;
    uint32_t uptime_ms;
    uint8_t  tries;
    bool     pending;
};
static Press g_queue[BUTTON_QUEUE];
static uint32_t g_q_count      = 0;
static uint32_t g_q_dropped    = 0;
static uint32_t g_last_retry   = 0;
static bool     g_new_press    = false;
static bool     g_pattern_req  = false;
static uint8_t  g_pattern_kind = 0;

// ---- LED 图案引擎（无 delay，纯状态机） ----
struct LedPat {
    uint32_t on_ms, off_ms;
    uint8_t  left;
    uint32_t t0;
    bool     on, active;
};
static LedPat g_led = {};

static void led_write(bool on) {
    if (PIN_LED > 250) return;
    digitalWrite(PIN_LED, on ? LED_ON_LEVEL : !LED_ON_LEVEL);
}

static void led_start(uint32_t on_ms, uint32_t off_ms, uint8_t times) {
    g_led.on_ms  = on_ms;
    g_led.off_ms = off_ms;
    g_led.left   = times;
    g_led.t0     = millis();
    g_led.on     = true;
    g_led.active = true;
    led_write(true);
}

static void led_tick() {
    if (!g_led.active) return;
    uint32_t now = millis();
    if (g_led.on) {
        if (now - g_led.t0 >= g_led.on_ms) {
            g_led.on = false; g_led.t0 = now; led_write(false);
            if (--g_led.left == 0) g_led.active = false;
        }
    } else if (now - g_led.t0 >= g_led.off_ms) {
        g_led.on = true; g_led.t0 = now; led_write(true);
    }
}

// ---- 上传（手拼 JSON，复用 uplink HTTP 出口） ----
static bool upload_one(const Press &p, uint32_t dropped) {
    DeviceSnapshot s = {}; if (g_snap) g_snap(&s);
    String j; j.reserve(256);
    j += "{\"device_mac\":\""; j += s.mac ? s.mac : "";
    j += "\",\"boot_id\":\""; j += s.boot_id ? s.boot_id : "";
    j += "\",\"press_seq\":"; j += String(p.seq);
    j += ",\"uptime_ms\":";  j += String(p.uptime_ms);
    j += ",\"fw\":\"";        j += s.fw_version ? s.fw_version : "";
    if (s.has_device_time) { j += "\",\"t_device_ntp_ms\":"; j += String((unsigned long)s.t_device_ntp_ms); }
    else j += "\"";
    j += ",\"ntp_synced\":"; j += s.ntp_synced ? "true" : "false";
    j += ",\"ntp_age_s\":";  j += String(s.ntp_sync_age_s);
    j += ",\"queue_dropped\":"; j += String(dropped);
    j += "}";

    HTTPClient http;
    http.setTimeout(3000); http.setConnectTimeout(3000);
    if (!http.begin(String(SERVER_URL) + "/api/v1/button")) return false;
    http.addHeader("Content-Type", "application/json");
    http.addHeader("X-Ingest-Token", INGEST_TOKEN);
    int code = http.POST(j);
    http.end();
    return code == 201 || code == 200; // 200=幂等命中，不丢
}

// ---- 公开接口 ----
void button_begin(SnapshotFn snap) {
    g_snap = snap;
    if (PIN_LED <= 250) { pinMode(PIN_LED, OUTPUT); led_write(false); }
    if (BUTTON_PIN <= 250) pinMode(BUTTON_PIN, INPUT_PULLUP);
}

void button_poll() {
    led_tick();  // 图案引擎每循环 tick 一次，绝不阻塞
    if (g_pattern_req) {
        g_pattern_req = false;
        if (g_pattern_kind == 1)      led_start(ACK_ON_MS, ACK_OFF_MS, ACK_TIMES);
        else if (g_pattern_kind == 2) led_start(CANCEL_ON_MS, CANCEL_OFF_MS, CANCEL_TIMES);
    }

    // 消抖扫描
    if (BUTTON_PIN > 250) return;
    int raw = digitalRead(BUTTON_PIN);
    if (raw != g_raw_last) { g_raw_last = raw; g_change_ms = millis(); return; }
    if (millis() - g_change_ms < BUTTON_DEBOUNCE_MS) return;
    if (raw == g_stable) return;
    g_stable = raw;
    if (raw == LOW) {  // 按下沿
        // 本地反馈立即闪：不等网络
        led_start(PRESS_ON_MS, 0, 1);
        // 入队
        Press p = {}; p.seq = g_press_seq++; p.uptime_ms = millis(); p.pending = true;
        if (g_q_count < BUTTON_QUEUE) {
            g_queue[(g_q_count++) % BUTTON_QUEUE] = p;
        } else {
            g_q_dropped++;  // 队列满：丢弃计数不静默
        }
        g_new_press = true;
    }

    // 重试上传
    if (!g_new_press && g_q_count == 0) return;
    if (WiFi.status() != WL_CONNECTED) return;
    uint32_t now = millis();
    if (!g_new_press && now - g_last_retry < 2000) return; // 节流：2s 一次
    g_last_retry = now;
    g_new_press = false;

    uint32_t drop_now = g_q_dropped;
    for (uint32_t i = 0; i < g_q_count; ) {
        Press &p = g_queue[i];
        if (!p.pending) { i++; continue; }
        if (upload_one(p, drop_now)) {
            p.pending = false;
            // 压缩队列：成功的往前挪
            for (uint32_t j = i + 1; j < g_q_count; j++) g_queue[j - 1] = g_queue[j];
            g_q_count--;
            drop_now = 0; // 已随成功上报带出
                } else if (++p.tries >= 5) {
            // 重试 5 次仍失败 = 放弃该条并记丢弃
            g_q_dropped++;
            for (uint32_t j = i + 1; j < g_q_count; j++) g_queue[j - 1] = g_queue[j];
            g_q_count--;
                } else {
            i++;
        }
    }
}

bool button_play_decision(const char *decision, IdleFn idle) {
    if (!decision) return false;
    uint8_t k = (strcmp(decision, "ack") == 0) ? 1
              : (strcmp(decision, "cancel") == 0) ? 2 : 0;
    if (!k) return false;
    g_pattern_kind = k; g_pattern_req = true;
    // 等图案放完，期间让连续流照常跑
    uint32_t t0 = millis();
    uint32_t d  = (k == 1) ? (ACK_ON_MS + ACK_OFF_MS) * ACK_TIMES + 200
                           : (CANCEL_ON_MS + CANCEL_OFF_MS) * CANCEL_TIMES + 200;
    while (millis() - t0 < d) { led_tick(); if (idle) idle(); delay(10); }
    return true;
}

bool button_upload_pending() {
    for (uint32_t i = 0; i < g_q_count; i++)
        if (g_queue[i].pending) return true;
    return false;
}