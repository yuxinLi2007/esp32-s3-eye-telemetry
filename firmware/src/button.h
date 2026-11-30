#pragma once

// 第3周：板上按键 → 本地立即物理反馈 → 上报服务端 → Web 回应 → 播放决定反馈。
//
// 闭环里"本地反馈"排在最前面，而且刻意不等网络：
// 佩戴者按下去的那一瞬间，WiFi 可能正好断了。如果反馈依赖服务端往返，
// 断网时按钮就是死的——用户分不清"设备坏了"还是"网断了"。
// 所以按下 → LED 立刻闪，是纯本地动作；上报只是把事件送出去，
// 失败了在板上排队重试，排队溢出丢弃的数量随下一次成功上报如实带出去。

#include <Arduino.h>
#include "command.h"   // 复用 SnapshotFn/IdleFn

// 待传队列长度（板端 RAM 约束，按键事件远小于采样样本）
#define BUTTON_QUEUE 8

// LED 引脚与有效电平（ESP32-S3-EYE 板载 RGB LED 的绿色通道）
// 未接 LED 的裸板可设 PIN_LED=255 禁用物理反馈，只留上报逻辑
#define PIN_LED        48
#define LED_ON_LEVEL   HIGH
#define BUTTON_PIN     47          // 板载 BOOT 按键（低电平有效）
#define BUTTON_DEBOUNCE_MS 30     // 消抖：机械按键抖动约 5~20ms

void button_begin(SnapshotFn snap);

// 在 loop() 里调用（不要求 WiFi 已连接：按键与本地反馈必须离线可用）。
void button_poll();

// 播放"回应/取消"的物理反馈。decision = "ack" | "cancel"。
bool button_play_decision(const char *decision, IdleFn idle);

// 还有按键事件没传出去时为 true。
bool button_upload_pending();