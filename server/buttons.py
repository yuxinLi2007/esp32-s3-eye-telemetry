"""第3周：按键事件闭环 —— 板上按键上报、Web 实时展示、Web 回应/取消回传设备。

延续前两周的三条口径：数据来源可追溯 / 时间戳可信度明确 / 失败必须可见。

  - 一次按键 = 一条 button_events 记录。幂等键 (device_mac, boot_id, press_seq)。
  - 权威时间是 t_server_ms。板端时间照旧只作参考，可信度由前端按同一规则打标。
  - Web 回应/取消复用第2周指令通道：commands.create(op="notify")。
"""

import sqlite3

import commands
from commands import BOOT_RE, MAC_RE, CommandError, now_ms

RECEIVED  = "received"
ACKED     = "acked"
CANCELLED = "cancelled"

STATE_TEXT = { RECEIVED: "待回应", ACKED: "已回应", CANCELLED: "已取消" }

SCHEMA = """
CREATE TABLE IF NOT EXISTS button_events (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    device_mac        TEXT NOT NULL,
    boot_id           TEXT NOT NULL,
    press_seq         INTEGER NOT NULL,
    fw_version        TEXT,
    t_press_uptime_ms INTEGER,
    t_device_ntp_ms   INTEGER,
    ntp_synced        INTEGER NOT NULL DEFAULT 0,
    ntp_sync_age_s    INTEGER,
    queue_dropped     INTEGER NOT NULL DEFAULT 0,
    t_server_ms       INTEGER NOT NULL,
    state             TEXT NOT NULL DEFAULT 'received',
    decision          TEXT,
    request_id        TEXT,
    t_decided_ms      INTEGER,
    decided_by        TEXT,
    respond_count     INTEGER NOT NULL DEFAULT 0
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_button_press
    ON button_events (device_mac, boot_id, press_seq);
CREATE INDEX IF NOT EXISTS idx_button_state ON button_events (state, t_server_ms);
"""


def ensure_schema(conn):
    conn.executescript(SCHEMA); conn.commit(); return conn


def record(conn, *, device_mac, boot_id, press_seq, fw_version=None,
           uptime_ms=None, t_device_ntp_ms=None, ntp_synced=False,
           ntp_age_s=None, queue_dropped=0, now=None):
    """板上一次按键上报（幂等）。返回 (row dict, created:bool)。"""
    now = now_ms() if now is None else now
    mac = (device_mac or "").strip().upper()
    ensure_schema(conn)
    old = conn.execute(
        "SELECT * FROM button_events WHERE device_mac=? AND boot_id=? AND press_seq=?",
        (mac, boot_id, press_seq)).fetchone()
    if old is not None:
        return dict(old), False
    cur = conn.execute(
        """INSERT INTO button_events
           (device_mac, boot_id, press_seq, fw_version, t_press_uptime_ms,
            t_device_ntp_ms, ntp_synced, ntp_sync_age_s, queue_dropped, t_server_ms)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (mac, boot_id, press_seq, fw_version, uptime_ms,
         t_device_ntp_ms, 1 if ntp_synced else 0, ntp_age_s, queue_dropped, now))
    conn.commit()
    return dict(conn.execute(
        "SELECT * FROM button_events WHERE id=?", (cur.lastrowid,)).fetchone()), True


def list_events(conn, limit=50, state=None):
    ensure_schema(conn)
    where, params = "", []
    if state:
        where = "WHERE state=?"; params.append(state)
    params.append(limit)
    rows = conn.execute(
        "SELECT * FROM button_events %s ORDER BY t_server_ms DESC, id DESC LIMIT ?"
        % where, params).fetchall()
    return [dict(r) for r in rows]


def respond(conn, event_id, decision, *, created_by="web", note=None, now=None):
    """对一条按键事件回应（ack/cancel），经指令通道下发 notify。"""
    now = now_ms() if now is None else now
    if decision not in ("ack", "cancel"):
        raise CommandError("decision 只能是 ack / cancel", "bad_decision")
    row = conn.execute("SELECT * FROM button_events WHERE id=?",
                       (int(event_id),)).fetchone()
    if row is None:
        raise CommandError("按键事件不存在", "not_found", 404)
    d = dict(row)
    token = "btn-" + commands.secrets.token_hex(8)
    cmd, _ = commands.create(
        conn, device_mac=d["device_mac"], op="notify",
        params={"decision": decision, "event_id": int(event_id)},
        client_token=token, note=note, created_by=created_by)
    conn.execute(
        "UPDATE button_events SET state=?, decision=?, request_id=?,"
        " t_decided_ms=?, decided_by=?, respond_count=respond_count+1 WHERE id=?",
        (ACKED if decision == "ack" else CANCELLED, decision,
         cmd["request_id"], now, created_by, int(event_id)))
    conn.commit()
    return dict(conn.execute("SELECT * FROM button_events WHERE id=?",
               (int(event_id),)).fetchone())


def stats(conn):
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT state, COUNT(*) AS n FROM button_events GROUP BY state").fetchall()
    out = {"total": 0, "received": 0, "acked": 0, "cancelled": 0}
    for r in rows:
        out[r["state"]] = r["n"]; out["total"] += r["n"]
    return out