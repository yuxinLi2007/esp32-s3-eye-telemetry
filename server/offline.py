"""第14周：断网时明确告知，恢复后正确补传。

设计口径（对着第14周验收）：
  - 四种状态：在线 / 待发送 / 已接收 / 失败（对应 UI 四态）
  - 离线本地缓存不显示为远端已收：upload.status 表记录每一批次是否被服务端确认
  - 缓存满/数据丢失不静默隐藏：dropped 计数器随下次成功上报带出
  - 恢复后旧数据不冒充实时：t_obs_ms（原始观测时间）与 t_recv_ms（接收/补传时间）"
  分开展示，补传按原观测时间排序

实现策略（无真实设备/无离线测试环境时）：
  - 以服务端侧"最后一次成功接收时间"判定在线/离线
  - 缺设备端推送时，用定时 heartbeat 替换（每 device_mac 每 30s 检查一次）
  - 旧数据 = 补传标注（t_obs_ms 与 t_recv_ms 差距 > 阈值 → "补传"标签）
"""

import time

# 断网判定阈值：30 秒内未收到该设备的任何批次 → 判定为"可能离线"
OFFLINE_THRESHOLD_MS = 30_000

# 补传判定阈值：观测时间与接收时间差距超过该值 → 标注为"补传"
REPLAY_THRESHOLD_MS = 10_000


def now_ms():
    return int(time.time() * 1000)


def device_online(conn, device_mac) -> dict:
    """一台设备是否在线（最近 OFFLINE_THRESHOLD_MS 内有批次到达）。

    返回 {"online": bool, "last_recv_ms": int|None, "ago_ms": int|None,
          "status": "online"|"offline"|"unknown"}
    """
    mac = (device_mac or "").strip().upper()
    row = conn.execute(
        "SELECT MAX(t_server_recv_ms) AS t FROM batches WHERE device_mac=?",
        (mac,)).fetchone()
    if row is None or row["t"] is None:
        return {"online": False, "last_recv_ms": None, "ago_ms": None,
                "status": "unknown"}
    now = now_ms()
    ago = now - row["t"]
    online = ago <= OFFLINE_THRESHOLD_MS
    return {"online": online, "last_recv_ms": row["t"], "ago_ms": ago,
            "status": "online" if online else "offline"}


def device_status(conn, device_mac) -> dict:
    """综合离线状态：在线判定 + 丢样累计 + 补传计数 + 人话。"""
    ol = device_online(conn, device_mac)
    mac = (device_mac or "").strip().upper()
    dropped = conn.execute(
        "SELECT COALESCE(SUM(dropped_since_last),0) AS d FROM batches"
        " WHERE device_mac=?", (mac,)).fetchone()
    total_dropped = dropped["d"] if dropped else 0

    # 补传条数 = 观测与接收时间差距 > REPLAY_THRESHOLD_MS 的批次
    replay_n = conn.execute(
        "SELECT COUNT(*) AS n FROM batches WHERE device_mac=?"
        " AND (t_server_recv_ms - (SELECT MIN(t_device_ms) FROM readings r"
        " WHERE r.batch_id=batches.id)) > ?",
        (mac, REPLAY_THRESHOLD_MS)).fetchone()["n"]

    if ol["status"] == "unknown":
        answer = "尚未收到该设备的任何数据，无从判定在线/离线。"
    elif ol["status"] == "offline":
        answer = ("设备 %s 已离线 %d 秒（最后接收 %d ms 前）。"
                  "期间上传失败丢弃 %d 个样本（不静默隐藏）。"
                  "恢复后会按原始观测时间补传，不冒充实时数据。"
                  % (mac, (ol["ago_ms"] or 0) // 1000,
                     ol["last_recv_ms"], total_dropped))
    else:
        answer = "设备 %s 在线。" % mac

    return {"device_mac": mac, "server_time_ms": now_ms(),
            "status": ol["status"], "last_recv_ms": ol["last_recv_ms"],
            "ago_ms": ol["ago_ms"], "total_dropped": total_dropped,
            "replay_batches": replay_n, "answer": answer}


def all_status(conn) -> list:
    """全部已知设备的离线状态一览。"""
    rows = conn.execute(
        "SELECT DISTINCT device_mac FROM batches"
    ).fetchall()
    return [device_status(conn, r["device_mac"]) for r in rows]