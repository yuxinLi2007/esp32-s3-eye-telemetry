"""第13周：运行位置清单与能力路由测试。

验证：/api/v1/capability 返回 manifest 含预期模块、
未配置外部服务时 available=false、离线能力独立标注、
answer 人话包含"降级"提示。
"""

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent))
import app as app_module

# 确保所有外部服务都未配置（模拟无真实模型环境）
_original_environ = {}


@pytest.fixture(autouse=True)
def clean_ext_env(monkeypatch):
    for k in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL",
              "VOICE_ASR_URL", "VOICE_TTS_URL", "VOICE_API_KEY",
              "VISION_BASE_URL", "VISION_API_KEY"):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "DB_PATH", str(tmp_path / "t.db"))
    with TestClient(app_module.app) as c:
        yield c


def test_capability_returns_manifest(client):
    r = client.get("/api/v1/capability")
    assert r.status_code == 200
    j = r.json()
    assert j["version"] == "week13-r1"
    assert len(j["manifest"]) >= 10


def test_capability_local_vs_network(client):
    j = client.get("/api/v1/capability").json()
    local = j["local_capabilities"]
    network = j["network_capabilities"]
    # 板端功能必须包含在 local 中
    assert "sensors" in local
    assert "button" in local
    assert "stream_loop" in local
    # LLM/Voice/Vision 是 network 依赖
    assert "llm" in network or "asr" in network


def test_capability_external_unavailable(client):
    j = client.get("/api/v1/capability").json()
    for m in j["manifest"]:
        if m["function"] in ("llm", "asr", "tts", "vision"):
            assert m["available"] is False, \
                "未配置外部服务时 %s 应为 unavailable" % m["function"]


def test_capability_answer_mentions_degradation(client):
    j = client.get("/api/v1/capability").json()
    assert "不可用" in j["answer"] or "降级" in j["answer"] \
        or "只" in j["answer"]


def test_capability_offline_still_has_device(client):
    """关闭外网后板端采集/按键/LED 仍运行。"""
    j = client.get("/api/v1/capability").json()
    device_funcs = [m["function"] for m in j["manifest"]
                    if m["location"] == "device" and m["available"]]
    assert "sensors" in device_funcs
    # 按键是第3周新增的本地功能
    assert "button" in device_funcs


def test_capability_with_llm_configured(monkeypatch, client):
    monkeypatch.setenv("LLM_BASE_URL", "http://llm.example/v1")
    monkeypatch.setenv("LLM_API_KEY", "k")
    monkeypatch.setenv("LLM_MODEL", "m")
    j = client.get("/api/v1/capability").json()
    llm = next(m for m in j["manifest"] if m["function"] == "llm")
    assert llm["available"] is True