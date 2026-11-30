"""第13周：目标端推理连接 —— 运行位置清单与本地/联网能力路由。

设计口径：
  - 不预设大语言/语音/VLM在微控制器上运行：如实标注各功能运行位置
  - 区分"联网增强"与"本地基础反馈"：关键能力不可用时提供降级操作
  - 运行位置清单可编程查询：供界面与状态回答实时展示
"""

import os

# 各模块的默认运行位置：device（板端）/ edge（近端边缘）/ server（服务器）/ external（外部服务）
DEFAULT_LOCATIONS = {
    "sensors":     "device",      # 加速度计/麦克风 — 板端 I2C/I2S 原生采集
    "ntp":         "device",      # 时间同步 — 板端 SNTP 查询
    "stream_loop": "device",      # 连续采样+环形缓冲 — 板端主循环
    "ingest":      "server",      # 数据入库 — 服务端 FastAPI
    "trust_time":  "server",      # 时间戳可信度派生 — 服务端 db.trust_level
    "commands":    "server",      # 指令状态机 — 服务端 commands.py
    "command_exec":"device",      # 指令领取/解析/采集 — 板端 command.cpp
    "button":      "device",      # 物理按键+LED 反馈 — 板端 GPIO，离线可用
    "assistant":   "server",      # 自然语言解析 — 服务端 + LLM 外部调用
    "llm":         "external",    # 语言模型 — 外部 OpenAI-compatible API
    "asr":         "external",    # 语音识别 — 外部 API（不能板上运行）
    "tts":         "external",    # 语音合成 — 外部 API
    "vision":      "external",    # 视觉推理 — 外部模型（或近端边缘）
    "ui":          "edge",        # Web 界面 — 浏览器端（可本地 file:// 直开）
    "reminders":   "server",      # 提醒偏好与去重 — 服务端 remind.py
    "offline_buf": "device",      # 离线排队 — 板端按键队列/环形缓冲（复用已有）
}

# 环境变量可覆盖位置（如 VISION_BASE_URL 未配置：端侧推理未就绪 → "unavailable"）
# 外部服务未配置时标记为 unavailable，而不是假装在运行
EXTERNAL_SERVICES = {
    "llm":    ("LLM_BASE_URL",    "语言模型"),
    "asr":    ("VOICE_ASR_URL",   "语音识别"),
    "tts":    ("VOICE_TTS_URL",   "语音合成"),
    "vision": ("VISION_BASE_URL", "视觉推理"),
}


def capability() -> dict:
    """运行位置清单 + 各能力的可用状态。

    返回 { manifest: [{function, location, available, reason}],
            local_capabilities: [...离线仍可用...],
            network_capabilities: [...需网络...] }
    """
    manifest = []
    for func, loc in DEFAULT_LOCATIONS.items():
        avail = True
        reason = ""
        if loc == "external":
            env_key, label = EXTERNAL_SERVICES.get(func, (None, func))
            if env_key and not os.environ.get(env_key, "").strip():
                avail = False
                reason = "%s 未配置（%s）" % (label, env_key)
            elif func == "vision":
                # 视觉推理可配置为近端边缘（有 VISION_BASE_URL 时仍按所在机器标注）
                if os.environ.get("VISION_BASE_URL", "").strip():
                    reason = "已配置（走 %s）" % os.environ["VISION_BASE_URL"][:60]
        elif loc == "edge":
            reason = "浏览器端渲染，可本地 file:// 直开" if func == "ui" else ""
        elif loc == "device":
            reason = "板端原生采集，离线可用"
        manifest.append({
            "function": func,
            "location": loc,
            "available": avail,
            "reason": reason,
        })

    local = [m for m in manifest if m["location"] == "device" and m["available"]]
    network = [m for m in manifest if m["location"] in ("server", "external")]

    return {
        "ok": True,
        "version": "week13-r1",
        "manifest": manifest,
        "local_count": len(local),
        "network_count": len(network),
        "local_capabilities": [m["function"] for m in local],
        "network_capabilities": [m["function"] for m in network],
        "answer": _answer(manifest),
    }


def _answer(manifest) -> str:
    unavail = [m for m in manifest if not m["available"]]
    if unavail:
        names = "、".join(m["function"] for m in unavail)
        return ("运行位置清单（规则版本 week13-r1）：%d 项功能分布在设备端/边缘/服务器/外部服务。"
                "以下外部服务未配置：%s——相关能力不可用，系统降级到本地基础反馈；"
                "关闭外网后板端采集/按键/LED/本地反馈仍运行。"
                % (len(manifest), names))
    return ("运行位置清单（规则版本 week13-r1）：%d 项功能分布在设备端/边缘/服务器/外部服务。"
            "关闭外网后板端采集/按键/LED/本地反馈仍运行，仅联网增强功能（LLM/Voice/Vision）不可用。"
            % len(manifest))