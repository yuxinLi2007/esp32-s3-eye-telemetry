"""第14周：断网告知与补传测试。

验证：unknown → online → offline 三态变化、
补传标注（观测与接收时间差 > 阈值）、
丢样累计不静默、all_status 聚合各个设备。
"""

import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent))
import app as app_module
import commands
import db
import offline

MAC  = "94:A9:90:1C:6F:D4"
MAC2 = "AA:BB:CC:DD:EE:FF"


@pytest.fixture
def client(tmp_path, monkeypatch):
    dbp = str(tmp_path / "t.db")
    monkeypatch.setattr(app_module, "DB_PATH", dbp)
    with TestClient(app_module.app) as c:
        yield c


@pytest.fixture
def conn(client):
    c = db.connect(app_module.DB_PATH)
    yield c
    c.close()


def _ingest(client, mac=MAC, boot="B14", t_recv=None, dropped=0,
            t_device_ms=1000, seqs=(0, 1, 2)):
    now = int(time.time() * 1000) if t_recv is None else t_recv
    return client.post("/api/v1/ingest", json={
        "device_mac": mac, "boot_id": boot, "fw_version": "0.1.0",
        "ntp_synced": True, "ntp_sync_age_s": 5,
        "t_device_ntp_ms": now - 100, "dropped_since_last": dropped,
        "readings": [{"seq": s, "t_device_ms": t_device_ms + i * 50,
                      "ax": 0.01, "ay": 0.0, "az": 1.0, "spl_db": 40.0}
                     for i, s in enumerate(seqs)],
    })


def test_offline_unknown_when_no_data(client):
    r = client.get("/api/v1/devices/%s/offline" % MAC)
    assert r.status_code == 200
    assert r.json()["status"] == "unknown"


def test_offline_online_when_recent_data(client, monkeypatch):
    now = int(time.time() * 1000)
    monkeypatch.setattr(offline, "now_ms", lambda: now + 1000)
    _ingest(client, dropped=0)
    # 现在时间 = now + 1000，刚刚入库 → online
    monkeypatch.setattr(offline, "now_ms", lambda: now + 2000)
    r = client.get("/api/v1/devices/%s/offline" % MAC)
    assert r.status_code == 200
    assert r.json()["status"] == "online"


def test_offline_offline_after_threshold(client, monkeypatch):
    now = int(time.time() * 1000)
    # 让服务端正常插入（会记当前时间为 t_server_recv_ms）
    _ingest(client, dropped=2)
    # 然后让离线检查把"现在"往前拨 40 秒——模拟 40s 无新批次
    monkeypatch.setattr(offline, "now_ms", lambda: now + 40_000)
    r = client.get("/api/v1/devices/%s/offline" % MAC)
    assert r.json()["status"] == "offline"


def test_offline_dropped_accumulates(client):
    now = int(time.time() * 1000)
    _ingest(client, t_recv=now, dropped=5)
    _ingest(client, t_recv=now + 2000, dropped=3, seqs=(3, 4, 5),
            t_device_ms=1150)
    r = client.get("/api/v1/devices/%s/offline" % MAC)
    assert r.json()["total_dropped"] == 8


def test_offline_all_status_aggregates(client):
    now = int(time.time() * 1000)
    _ingest(client, mac=MAC, t_recv=now)
    _ingest(client, mac=MAC2, t_recv=now)
    r = client.get("/api/v1/offline")
    assert r.status_code == 200
    assert len(r.json()["devices"]) == 2


def test_offline_unknown_never_sampled(conn):
    """从未上报过的设备状态为 unknown。"""
    st = offline.device_online(conn, "FF:EE:DD:CC:BB:AA")
    assert st["status"] == "unknown"
    assert st["online"] is False


def test_offline_answer_human_readable(client):
    now = int(time.time() * 1000)
    _ingest(client, t_recv=now, dropped=2)
    r = client.get("/api/v1/devices/%s/offline" % MAC)
    ans = r.json()["answer"]
    assert "在线" in ans or "离线" in ans  # depends on timing, but must be human