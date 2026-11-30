# 第 18 周：现场验收与联合复盘

> 本周问题：能否用一个正常任务和一个失败任务，说明原型真正具备的能力？

## 最终版本

| 项目 | 值 |
|------|-----|
| 仓库 | `https://github.com/yuxinLi2007/PocketPilot`（集成目标） |
| 分支 | `dsh/audit-18weeks`（开发）→ `main`（发布候选） |
| 版本 | v0.3.0-audit（固件 fw 0.3.0） |
| 测试通过 | **269 pytest + 123 demo + 162 cmd_sim** |
| 依赖 | Python 3.10+ / FastAPI 0.141 / pytest 9.2 / PlatformIO 6.2 |

## 正常任务：采集→查看→按键→回应

```
操作序列：
1. 启动服务端（uvicorn） → /health 200
2. 烧录板端（pio run -t upload） → 串口打印 boot_id + MAC + WiFi 连接
3. 打开 Web 页面 → 曲线自动画出，指标卡显示 NTP 新鲜
4. 输入"查看数据" → 自然语言返回"最近数据来自 XX（boot YYY）"
5. 输入"重新采集 20 条" → 指令 pending→claimed→running→done，样本数 20
6. 按键 → LED 闪 → Web 面板出现 → 点击"回应" → LED 两下慢闪
7. 输入"现在什么情况" → 返回三层上下文（已知事实+待确认信息）

证据：
|- /health → {"ok": true, "server_time_ms": ...}
|- /api/v1/status → {"total_readings": ..., "last_batch": {...}}
|- /api/v1/commands/{rid} → {"state": "done", "n_samples": 20}
|- /api/v1/button → {"events": [{"state": "acked", "decision": "ack"}]}
|- /api/v1/context → {"facts": [...], "open_questions": [...]}
```

## 失败任务：遮挡→询问→忽略→冷却→不再打扰

```
操作序列：
1. 上传一张遮挡图像（demo_week9.py S1 流程）
2. analyze → 画面不可用(occluded) → 系统主动询问"要重拍吗"
3. 用户说"忽略" → 询问关闭，进入 5min 冷却
4. 再上传一张新遮挡图像 → analyze → ask_note=cooldown（不再询问）
5. 恢复网络后（已过冷却）→ analyze → 恢复询问

证据：
|- /api/v1/snapshots/{id}/analyze → {"ask": {"state": "open"}}
|- /api/v1/snapshots/{id}/ask (ignore) → {"ask": {"state": "ignored"}}
|- /api/v1/reminders/prefs → {"channels": {"vision_ask": {"value": "on"}}}
|- /api/v1/reminders/report → {"fired_before_pref_change": 1, "replays_not_refired": 1}
```

## 运行位置清单

| 功能 | 运行位置 | 离线可用 | 证据 |
|------|----------|----------|------|
| 传感器采集 | ESP32-S3-EYE 板端 | ✅ | firmware/src/sensors.cpp |
| NTP 时间同步 | 板端（SNTP 查询） | ❌（需网络） | main.cpp on_sntp_sync |
| 按键+LED | 板端（GPIO） | ✅ | button.cpp（循环独立于 WiFi） |
| 数据入库 | 服务端（FastAPI+SQLite） | ❌ | server/app.py |
| 指令状态机 | 服务端 | ❌ | server/commands.py |
| LLM 意图解析 | 外部 API（OpenAI-compatible） | ❌ | assistant.py _ask_llm |
| 语音识别/合成 | 外部 API | ❌ | voice.py ASR_URL/TTS_URL |
| 视觉推理 | 外部 API 或近端边缘 | ❌ | vision.py VISION_BASE_URL |
| Web 界面 | 浏览器（可 file:// 直开） | ✅（本机） | static/index.html |

## 未完成能力（明确列出）

1. **VPS 公网部署** — 方案已写在 README，尚未实测；本地 127.0.0.1 可完全验证
2. **固件 HTTPS** — 令牌目前明文上路；WiFiClientSecure + 证书校验未实现
3. **真实模型调用** — LLM_BASE_URL/VISION_BASE_URL 未配置，全部降级到关键字规则+回放标注
4. **真实设备采集** — development-log.md 叙述性记录 MAC `94:A9:90:1C:6F:D4`，无原始串口日志；周 3 按键+周 7 摄像头未在板上实测

## 仅视频/模拟的输出（明确标注）

| 输出 | 类型 | 标注 |
|------|------|------|
| demo_week7-12.py 的全部 PASS | 模拟设备(claim)+回放判类(sha256) | "回放标注，非真实推理证据" |
| command_sim.py 的 162 断言 | Python 假设备打真实 HTTP | "假设备模拟器" |
| seed_ui.py + ui_check.mjs | 合成数据库 + DOM 桩 | "合成数据前端回归" |
| test_voice.py 的 23 项测试 | monkeypatch 替换 _asr_request/_tts_request | "无真实 ASR/TTS 服务" |
| test_vision.py 的 22 项测试 | 回放路径（_replay_infer） | "source=replay" |

## 后续需要深化的三个问题

1. **模型对接**：所有 LLM/Voice/Vision 环境变量就绪后，需逐项验证结构化输出解析的正确性（包括分数越界、缺字段、JSON 非法等异常路径），并确认"诚实回答"口径在真实模型高置信度误判场景下仍然成立。
2. **上下文持久化**：当前 task_context 为进程内内存态（重启即清空）。若要做跨会话的用户偏好，需要将澄清状态、提醒偏好、配置版本序列化到 SQLite，并处理多设备间的上下文共享。
3. **系统时钟与 NTP 的漂移容错**：固件 NTP_RESYNC_MS(4min) 与 db.NTP_FRESH_S(300s) 的关系已加固（见 development-log.md 阶段 6），但若 NTP 服务器全部不可达、板子长时间离线，`device_clock_skew_ms` 会随系统时钟漂移持续增长——需加一道"漂移速率上限"兜底。

## 下一学期可继续使用的接口与代码

| 接口/代码 | 用途 | 可复用性 |
|-----------|------|----------|
| `commands.py` 状态机 | 任何指令通道的基础 | 高（request_id、幂等、sweep、过期处理均可独立使用） |
| `db.py` trust_level | 时间戳可信度派生 | 高（任何带 NTP 状态的传感器数据都可以用） |
| `remind.py` 偏好+回退 | 用户可控的提醒系统 | 高（渠道可扩展、config_version 可审计） |
| `button.cpp` 按键闭环 | 物理设备→无线→Web 的范式 | 中（需适配具体 GPIO 引脚和网络协议） |
| `capability.py` 运行位置清单 | 任何分布式系统的透明性需求 | 高（纯配置+环境检测，零依赖） |
| `offline.py` 离线状态 | 任何 IoT 系统的连接健康监控 | 高（仅依赖批次时间戳，与业务解耦） |