"""第12周（补齐项）验证：跨作用域恢复默认、短期上下文更新、多源交互增量。

对应课程第12周正文要求的另外三项：
  - "短期上下文更新"：偏好变更要立刻反映到本会话上下文；
  - "配置版本回退"：恢复默认必须真的生效（此前全局 off 时设备级 restore 会假成功）；
  - "展示多源交互增量"：本轮相对上一轮新增/消失了哪些事实。

跑法： cd server && python -m pytest test_week12_extra.py -q
"""

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent))
import app as app_module  # noqa: E402
import context  # noqa: E402
import db  # noqa: E402
import remind  # noqa: E402
import sources  # noqa: E402

MAC = "94:A9:90:1C:6F:D4"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "DB_PATH", str(tmp_path / "t.db"))
    with TestClient(app_module.app) as c:
        yield c


@pytest.fixture
def conn(client, tmp_path):
    c = db.connect(str(tmp_path / "t.db"))
    yield c
    c.close()


def _seed_device(conn, mac=MAC):
    """写一条批次，让 context.derive 认为这台设备"已知"。"""
    import time
    now = int(time.time() * 1000)
    db.insert_batch(conn, {
        "device_mac": mac, "boot_id": "B12", "fw_version": "0.3.0",
        "seq_first": 0, "seq_last": 2, "dropped_since_last": 0,
        "ntp_synced": True, "ntp_sync_age_s": 5,
        "t_device_ntp_ms": now, "t_server_recv_ms": now,
        "source_ip": "127.0.0.1", "source_ua": "test",
        "readings": [{"seq": i, "t_device_ms": 1000 + i * 50,
                      "ax": 0.0, "ay": 0.0, "az": 1.0, "spl_db": 40.0}
                     for i in range(3)],
    })


# ---------------------------------------------------------------- 跨作用域恢复默认
def test_restore_clears_global_fallback(conn):
    """全局 off + 设备级 restore：必须真的恢复默认，而不是返回 restored=True 却仍然 off。"""
    remind.apply_pref(conn, None, "vision_ask", "off", now=1_000)     # 全局 '*'
    assert remind.get_pref(conn, MAC, "vision_ask")["value"] == "off"

    out = remind.apply_pref(conn, MAC, "vision_ask", "restore", now=1_100)
    eff = remind.get_pref(conn, MAC, "vision_ask")

    assert out["restored"] is True
    assert out["value"] == remind.DEFAULT_PREF
    assert out["cleared_global"] is True
    assert eff is None or eff["value"] == remind.DEFAULT_PREF
    assert remind.gate(conn, MAC, "vision_ask", "snapshot:77", now=1_200)["fire"] is True


def test_restore_device_scope_still_clears_only_device(conn):
    """设备级 off + 设备级 restore：只清设备级，不误删全局（无全局记录时）。"""
    remind.apply_pref(conn, MAC, "vision_ask", "off", now=1_000)
    out = remind.apply_pref(conn, MAC, "vision_ask", "restore", now=1_100)
    assert out["restored"] is True and out["cleared_global"] is False
    assert remind.get_pref(conn, MAC, "vision_ask") is None


def test_restore_reports_log_with_global_clear(conn):
    remind.apply_pref(conn, None, "vision_ask", "off", now=1_000)
    remind.apply_pref(conn, MAC, "vision_ask", "restore", now=1_100)
    log = remind.pref_history(conn)
    assert log[0]["action"] == "restore"
    assert "cleared_global" in (log[0]["reason"] or "")


# ---------------------------------------------------------------- 短期上下文更新
def test_chat_remind_updates_session_context(client):
    """说了"这次不用提醒"之后，本会话上下文里应立刻能读到这次选择。"""
    cid = "ctx-week12-test"
    body = {"text": "这次不用提醒", "context_id": cid}
    j = client.post("/api/v1/assistant/chat", json=body).json()
    assert j["intent"]["action"] == "remind_off"
    assert j["context"]["reminder"]["value"] == "off"
    assert j["context"]["reminder"]["config_version"] >= 1
    assert any(e["event"] == "reminder_pref" for e in j["context"]["log"])

    # 同一会话再"恢复默认"→ 上下文里的值跟着变回 on
    j2 = client.post("/api/v1/assistant/chat",
                     json={"text": "恢复默认提醒", "context_id": cid}).json()
    assert j2["intent"]["action"] == "remind_restore"
    assert j2["context"]["reminder"]["value"] == "on"


def test_voice_context_endpoint_exposes_reminder(client):
    cid = "ctx-week12-view"
    client.post("/api/v1/assistant/chat",
                json={"text": "这次不用提醒", "context_id": cid})
    r = client.get("/api/v1/voice/context", params={"context_id": cid})
    assert r.status_code == 200
    assert r.json()["context"]["reminder"]["value"] == "off"


def test_remind_review_does_not_change_pref(client):
    cid = "ctx-week12-review"
    client.post("/api/v1/assistant/chat",
                json={"text": "这次不用提醒", "context_id": cid})
    before = client.get("/api/v1/reminders/prefs").json()["channels"]["vision_ask"]["value"]
    client.post("/api/v1/assistant/chat",
                json={"text": "提醒设置", "context_id": cid})
    after = client.get("/api/v1/reminders/prefs").json()["channels"]["vision_ask"]["value"]
    assert before == after == "off"


# ---------------------------------------------------------------- 多源交互增量
def test_increment_first_round_then_diff(conn):
    _seed_device(conn)
    first = remind.increment(conn, MAC, now=10_000)
    assert first["first_round"] is True
    assert first["removed"] == []
    assert first["by_source"]["观测"] >= 1

    # 第二轮：时间只推进 0.5s（各源时间窗不变）→ 事实集合不变，无新增
    second = remind.increment(conn, MAC, now=10_500)
    assert second["first_round"] is False
    assert second["added"] == [] and second["removed"] == []

    # 追加一条网络来源事件 → 下一轮应出现新增事实
    sources.record(conn, device_mac=MAC, boot_id="B12", source="net",
                   state="ok", t_obs_ms=10_600, t_recv_ms=10_600,
                   raw={"rssi": -40}, replay=False, batch_id=None)
    third = remind.increment(conn, MAC, now=10_700)
    assert third["first_round"] is False
    assert any("网络" in a["value"] for a in third["added"])
    assert "新增" in third["answer"]


def test_increment_endpoint(client):
    r = client.get("/api/v1/reminders/increment")
    assert r.status_code == 200
    j = r.json()
    assert j["ok"] is True and j["first_round"] is True
    assert "多源交互增量" in j["answer"]


def test_increment_survives_unknown_device(client):
    """未知设备：不编事实，增量如实为空。"""
    j = client.get("/api/v1/reminders/increment",
                   params={"device_mac": "FF:EE:DD:CC:BB:AA"}).json()
    assert j["facts"] == [] and j["added"] == []