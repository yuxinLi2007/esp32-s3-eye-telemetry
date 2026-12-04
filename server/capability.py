"""第13周：运行位置清单 + 本地/联网能力表（设备端 / 近端边缘 / 服务器 / 外部）。

本周问题的落点：「哪些功能在设备端运行，哪些依赖网络，断开外网后还能完成什么」。
本模块把答案做成可查询的事实（而不是文档里的一句声明）：

  - 每一项功能给出 location：device（板端）/ edge（近端边缘，含本机浏览器与本地规则推理）
    / server（服务端）/ external（外部云服务）；
  - available 反映"此刻是否真的可用"（外部服务未配置就是 False，不假装在线）；
  - 本地推理明确标注 target_device=pending：近端边缘验证 ≠ 端侧模型验收；
  - perf 给的是**实测**耗时（local_infer 每次推理落库），不是估算值。
"""

import os
import time

import local_infer
import vision


def now_ms():
    return int(time.time() * 1000)


def _ext(url_env):
    return bool(os.environ.get(url_env, "").strip())


def _vision_engine():
    try:
        return vision._pick_engine()
    except Exception:  # pragma: no cover - 防守
        return "replay"


def inventory(conn=None):
    """运行位置清单 + 本地/联网能力表。"""
    engine = _vision_engine()
    vision_loc = {"external": "external", "local": "edge",
                  "replay": "edge"}[engine]

    rows = [
        # ---- 板端（device）：断网仍可用 ----
        ("sensors", "device", True, "QMA6100P 加速度 + I2S 声压级，板端原生采集"),
        ("stream", "device", True, "采样循环 + 240 样本环形缓冲 + 丢弃计数"),
        ("button", "device", True, "按键消抖 + LED 物理反馈（本地确认不等网络）"),
        ("ntp", "device", True, "板端 SNTP 查询；无网络时同步年龄如实增长"),
        # ---- 近端边缘（edge）----
        ("ui", "edge", True, "浏览器渲染；file:// 直开自动连本机服务端"),
        ("local_infer", "edge", local_infer.available(),
         "本地规则基线（亮度/对比度/边缘能量）；非模型，目标设备验收待补"),
        # ---- 服务端（server）----
        ("ingest", "server", True, "入库鉴权 + 溯源字段 + 可信度派生"),
        ("command_sm", "server", True, "指令状态机（含绝对窗口上限）"),
        ("snapshots", "server", True, "按需图像、终态守卫、最少保留"),
        ("reminders", "server", True, "提醒门/去重/冷却/偏好回退（第12周）"),
        ("offline", "server", True, "在线/离线判定与丢样累计"),
        # ---- 外部服务（external）----
        ("llm", "external", _ext("LLM_BASE_URL"),
         "语言模型意图解析；未配置时降级到确定性关键字规则"),
        ("asr", "external", _ext("VOICE_ASR_URL"), "语音识别；未配置返回明确错误码"),
        ("tts", "external", _ext("VOICE_TTS_URL"), "语音合成；未配置返回明确错误码"),
        ("vision_model", "external", _ext("VISION_BASE_URL"),
         "外部视觉模型；未配置时由本地规则基线/回放接管并如实标注"),
    ]

    manifest = [
        {"function": fn, "location": loc, "available": bool(avail),
         "detail": detail,
         "target_device": "pending" if fn == "local_infer" else None}
        for fn, loc, avail, detail in rows
    ]

    local = [m["function"] for m in manifest
             if m["location"] in ("device", "edge") and m["available"]]
    network = [m["function"] for m in manifest
               if m["location"] in ("server", "external")]
    unavailable = [m["function"] for m in manifest if not m["available"]]

    perf = None
    if conn is not None:
        try:
            perf = local_infer.perf(conn)
        except Exception:  # pragma: no cover
            perf = None

    return {
        "ok": True,
        "version": "week13-r1",
        "server_time_ms": now_ms(),
        "vision_engine": engine,
        "vision_location": vision_loc,
        "target_device_acceptance": "pending",
        "manifest": manifest,
        "local_capabilities": local,
        "network_capabilities": network,
        "unavailable": unavailable,
        "perf": {"local_infer": perf},
        "answer": _answer(engine, local, unavailable, perf),
    }


def _answer(engine, local, unavailable, perf):
    eng = {"external": "外部真实模型", "local": "本地规则基线（近端边缘，非模型）",
           "replay": "回放标注（非真实推理）"}.get(engine, engine)
    parts = [
        "运行位置清单（规则版本 week13-r1）：%d 项本地能力在断网后仍可用（%s）。"
        % (len(local), "、".join(local)),
        "当前视觉推理引擎：%s。" % eng,
    ]
    if engine == "local":
        parts.append("注意：这是近端边缘验证，不是端侧模型验收；目标设备验收待补。")
    if unavailable:
        parts.append("以下外部能力未配置、当前不可用：%s（系统已降级，不假装在线）。"
                     % "、".join(unavailable))
    if perf and perf.get("count"):
        parts.append("本地推理实测耗时：p50 %s ms / p95 %s ms（样本 %d）。"
                     % (perf.get("p50_ms"), perf.get("p95_ms"), perf.get("count")))
    return "".join(parts)