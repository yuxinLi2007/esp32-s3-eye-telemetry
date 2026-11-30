"""第3周按键模块单元+集成测试。

验证：按键上报幂等(同boot+seq不重复)、Web回应走指令通道、
notify指令给设备、回应后事件状态更新、未配置token被拒等。
"""

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent))
import app as app_module
import buttons
import commands

MAC  = "94:A9:90:1C:6F:D4"
BOOT = "BTN-TEST-1"


@pytest.fixture
def client(tmp_path, monkeypatch):
    dbp = str(tmp_path / "t.db")
    monkeypatch.setattr(app_module, "DB_PATH", dbp)
    monkeypatch.setattr(commands, "now_ms", lambda: 1700000000000)
    with TestClient(app_module.app) as c:
        yield c


def test_button_record_idempotent(client):
    """同 device_mac+boot_id+press_seq 重复上报不新增。"""
    b = {"device_mac": MAC, "boot_id": BOOT, "press_seq": 0,
         "fw": "0.3.0", "uptime_ms": 1200}
    r1 = client.post("/api/v1/button", json=b)
    assert r1.status_code == 201
    assert r1.json()["created"] is True
    r2 = client.post("/api/v1/button", json=b)
    assert r2.status_code == 200
    assert r2.json()["created"] is False
    assert r2.json()["event"]["id"] == r1.json()["event"]["id"]


def test_button_list_and_stats(client):
    for i in range(3):
        client.post("/api/v1/button", json={
            "device_mac": MAC, "boot_id": BOOT, "press_seq": i, "fw": "0.3.0"})
    r = client.get("/api/v1/button?limit=10")
    assert r.status_code == 200 and len(r.json()["events"]) == 3
    s = client.get("/api/v1/button/stats")
    assert s.json()["stats"]["total"] == 3
    assert s.json()["stats"]["received"] == 3


def test_button_respond_creates_notify_command(client, monkeypatch):
    """回应动作 → 生成 notify 指令。"""
    monkeypatch.setattr(app_module, "CONTROL_TOKEN", "sekret")
    b = {"device_mac": MAC, "boot_id": BOOT, "press_seq": 42, "fw": "0.3.0"}
    r = client.post("/api/v1/button", json=b)
    assert r.status_code == 201
    eid = r.json()["event"]["id"]

    # 无 token 被拒
    nr = client.post("/api/v1/button/%d/respond" % eid,
                     json={"decision": "ack"})
    assert nr.status_code == 401

    # 有 token 成功
    rr = client.post("/api/v1/button/%d/respond" % eid,
                     json={"decision": "ack"},
                     headers={"X-Control-Token": "sekret"})
    assert rr.status_code == 200
    assert rr.json()["event"]["state"] == "acked"
    assert rr.json()["event"]["decision"] == "ack"

    # 命令通道里出现了 notify 指令
    c = client.get("/api/v1/commands")
    cmds = c.json()["commands"]
    assert any(cmd["op"] == "notify" for cmd in cmds)


def test_button_respond_cancel(client, monkeypatch):
    monkeypatch.setattr(app_module, "CONTROL_TOKEN", "sekret")
    b = {"device_mac": MAC, "boot_id": BOOT, "press_seq": 99, "fw": "0.3.0"}
    r = client.post("/api/v1/button", json=b)
    eid = r.json()["event"]["id"]
    rr = client.post("/api/v1/button/%d/respond" % eid,
                     json={"decision": "cancel"},
                     headers={"X-Control-Token": "sekret"})
    assert rr.status_code == 200
    assert rr.json()["event"]["state"] == "cancelled"


def test_button_notify_command_dispatch(client, monkeypatch):
    """notify op 必须能被 commands.create 接受（经 validate_params）。"""
    monkeypatch.setattr(app_module, "CONTROL_TOKEN", "sekret")
    r = client.post("/api/v1/commands", json={
        "device_mac": MAC, "op": "notify",
        "params": {"decision": "ack", "event_id": 1},
        "client_token": "test-n1"},
        headers={"X-Control-Token": "sekret"})
    assert r.status_code == 201
    assert r.json()["command"]["op"] == "notify"