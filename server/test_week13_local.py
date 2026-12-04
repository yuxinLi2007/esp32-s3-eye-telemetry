"""第13周验证：运行位置清单、本地（近端边缘）推理、断网可用性与如实标注。

对应当堂验证：
  1. 关闭外网后，指定本地推理与反馈仍运行 —— 用"外部服务全部未配置"模拟断网，
     断言本地规则引擎仍产出结构化结果，且明确标注 location=edge / 非模型；
  2. 仅电脑推理时标为"近端边缘验证，目标设备验收待补" —— 断言答复与字段都带此口径。

跑法： cd server && python -m pytest test_week13_local.py -q
"""

import io
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

sys.path.insert(0, str(Path(__file__).parent))
import app as app_module  # noqa: E402
import capability  # noqa: E402
import commands  # noqa: E402
import db  # noqa: E402
import local_infer  # noqa: E402
import snapshots  # noqa: E402
import vision  # noqa: E402

MAC = "94:A9:90:1C:6F:D4"
BOOT = "BOOT13"


# ---------------------------------------------------------------- 合成图像
def _png(mode):
    im = Image.new("L", (96, 96), 0)
    px = im.load()
    if mode == "dark":
        for y in range(96):
            for x in range(96):
                px[x, y] = 8
    elif mode == "flat":
        for y in range(96):
            for x in range(96):
                px[x, y] = 128
    elif mode == "gradient":
        for y in range(96):
            for x in range(96):
                px[x, y] = min(255, x * 255 // 95)
    else:  # noise：高对比、多边缘 → usable
        seed = 12345
        for y in range(96):
            for x in range(96):
                seed = (1103515245 * seed + 12345) & 0x7FFFFFFF
                px[x, y] = seed % 256
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture(autouse=True)
def no_external(monkeypatch, tmp_path):
    """模拟"断网/无外部服务"：所有外部能力一律未配置；本地引擎可用。"""
    for name in ("VISION_BASE_URL", "VISION_API_KEY", "VISION_MODEL"):
        monkeypatch.setattr(vision, name, "")
    monkeypatch.setattr(vision, "VISION_ENGINE", "auto")
    monkeypatch.setattr(snapshots, "SNAPSHOT_DIR", str(tmp_path / "snaps"))
    for k in ("LLM_BASE_URL", "VOICE_ASR_URL", "VOICE_TTS_URL"):
        monkeypatch.delenv(k, raising=False)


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


# ---------------------------------------------------------------- 本地规则推理本身
def test_local_engine_labels_dark_as_occluded():
    r = local_infer.classify(_png("dark"))
    assert r["label"] == "occluded"
    assert r["source"] == "local" and r["engine"] == "local_rule"
    assert r["location"] == "edge" and r["target_device"] == "pending"
    assert 0.0 <= r["score"] <= 1.0


def test_local_engine_labels_flat_as_occluded():
    assert local_infer.classify(_png("flat"))["label"] == "occluded"


def test_local_engine_labels_smooth_gradient_as_blurred():
    assert local_infer.classify(_png("gradient"))["label"] == "blurred"


def test_local_engine_labels_texture_as_usable():
    assert local_infer.classify(_png("noise"))["label"] == "usable"


def test_local_engine_rejects_undecodable_bytes():
    with pytest.raises(local_infer.LocalInferUnavailable):
        local_infer.classify(b"\xff\xd8\xff\xe0not-a-real-jpeg")


def test_local_engine_records_real_latency(conn):
    local_infer.classify(_png("noise"), conn=conn)
    p = local_infer.perf(conn)
    assert p["count"] == 1
    assert isinstance(p["p50_ms"], int) and p["p50_ms"] >= 0


# ---------------------------------------------------------------- 路由与断网可用
def test_engine_auto_prefers_local_without_external():
    assert vision._pick_engine() == "local"


def test_engine_replay_when_forced(monkeypatch):
    monkeypatch.setattr(vision, "VISION_ENGINE", "replay")
    assert vision._pick_engine() == "replay"


def test_engine_external_when_configured(monkeypatch):
    monkeypatch.setattr(vision, "VISION_BASE_URL", "http://model.invalid")
    assert vision._pick_engine() == "external"


def _seed_device(client, mac=MAC):
    """先让系统"见过"这台设备，否则助手会如实拒绝下发拍照指令。"""
    import time
    now = int(time.time() * 1000)
    client.post("/api/v1/ingest", json={
        "device_mac": mac, "boot_id": BOOT, "fw_version": "0.13.0",
        "ntp_synced": True, "ntp_sync_age_s": 5, "t_device_ntp_ms": now,
        "dropped_since_last": 0,
        "readings": [{"seq": i, "t_device_ms": now - 100 + i * 50,
                      "ax": 0.0, "ay": 0.0, "az": 1.0, "spl_db": 40.0}
                     for i in range(3)],
    })


def _snap_flow(client, data):
    _seed_device(client)
    j = client.post("/api/v1/assistant/chat", json={"text": "拍张照"}).json()
    rid = j["command"]["request_id"]
    r = client.post("/api/v1/commands/claim", content="%s|%s|0.13.0" % (MAC, BOOT))
    assert rid in r.text, r.text
    up = client.post("/api/v1/commands/%s/image" % rid, content=data,
                     headers={"X-Device-Mac": MAC, "X-Boot-Id": BOOT,
                              "Content-Type": "image/png"})
    assert up.status_code == 200, up.text
    sid = up.json()["snapshot"]["id"]
    client.post("/api/v1/commands/%s/result" % rid,
                json={"state": "done", "boot_id": BOOT})
    return sid


def test_analyze_offline_uses_local_and_labels_edge(client):
    """断网（无外部服务）时分析仍产出结果，且如实标注近端边缘/非模型。"""
    sid = _snap_flow(client, _png("noise"))
    r = client.post("/api/v1/snapshots/%d/analyze" % sid,
                    json={"task": "usability"})
    assert r.status_code == 200, r.text
    inf = r.json()["inference"]
    assert inf["source"] == "local"
    assert inf["engine"] == "local_rule"
    assert inf["location"] == "edge"
    assert inf["target_device"] == "pending"
    assert inf["playback"] is False


def test_analyze_forced_local_on_corrupt_image_reports_error(client):
    sid = _snap_flow(client, b"\xff\xd8\xff\xe0broken")
    # 通过重设模块级引擎强制 local（client 已启动，直接改 vision 模块属性）
    old = vision.VISION_ENGINE
    vision.VISION_ENGINE = "local"
    try:
        r = client.post("/api/v1/snapshots/%d/analyze" % sid,
                        json={"task": "usability"})
        inf = r.json()["inference"]
        assert inf["status"] == "error"
        assert inf["error_code"] == "local_infer_unavailable"
    finally:
        vision.VISION_ENGINE = old


def test_human_line_marks_local_as_edge_pending(client):
    sid = _snap_flow(client, _png("noise"))
    client.post("/api/v1/snapshots/%d/analyze" % sid, json={"task": "usability"})
    j = client.post("/api/v1/assistant/chat", json={"text": "识别结果"}).json()
    assert "近端边缘" in j["answer"]
    assert "目标设备验收待补" in j["answer"]
    assert "真实模型推理" not in j["answer"]


# ---------------------------------------------------------------- 能力清单
def test_capability_manifest_offline(client):
    j = client.get("/api/v1/capability").json()
    assert j["version"] == "week13-r1"
    by_fn = {m["function"]: m for m in j["manifest"]}
    assert by_fn["local_infer"]["location"] == "edge"
    assert by_fn["local_infer"]["target_device"] == "pending"
    assert by_fn["sensors"]["location"] == "device"
    assert by_fn["ingest"]["location"] == "server"
    assert by_fn["llm"]["available"] is False
    assert by_fn["vision_model"]["available"] is False
    assert j["local_capabilities"] and "sensors" in j["local_capabilities"]
    assert j["target_device_acceptance"] == "pending"


def test_capability_answer_states_edge_pending(client):
    j = client.get("/api/v1/capability").json()
    assert "近端边缘" in j["answer"]
    assert "不是端侧模型验收" in j["answer"]
    assert "不可用" in j["answer"]


def test_capability_perf_reflects_real_runs(client):
    sid = _snap_flow(client, _png("noise"))
    client.post("/api/v1/snapshots/%d/analyze" % sid, json={"task": "usability"})
    j = client.get("/api/v1/capability").json()
    perf = j["perf"]["local_infer"]
    assert perf["count"] >= 1 and perf["p50_ms"] is not None