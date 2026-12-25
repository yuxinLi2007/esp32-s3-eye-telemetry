"""第16周：第二轮任务测试确定的少量优先修复项 —— 回归守卫。

证据来自 `server/docs/week16-raw/`（3 位同伴 × 11 任务）：
  * T6 状态理解：3/3 失败。忙态 + 画面不可用时状态回答只有
    "设备正在执行采集（进度 —%）。"，`told_unusable=false`、`recoverable_hint=false`，
    三位同伴 Q2 都只能靠"请稍候"自己猜下一步。
  * T7C 误触发：3/3 失败。连说两次"重拍"让同设备未终结指令 1→2，
    后续"拍张照"被旧指令占位（`followup_blocked=true`）。

本文件守这两处修复；可用变异测试验证：把 `assistant.status_answer` 里补提示的
分支去掉 → 用例 1 失败；把 `assistant.recapture_answer` 的 live 守卫去掉 → 用例 2 失败。
"""
import pytest

import app as app_module
import vision
from test_asks import _label
from test_vision import analyze, chat, claim, seed_batch, snap_flow


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    import snapshots as snapshots_mod
    monkeypatch.setattr(app_module, "DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setattr(snapshots_mod, "SNAPSHOT_DIR", str(tmp_path / "snaps"))
    monkeypatch.setattr(snapshots_mod, "SNAPSHOT_KEEP_MAX", 100)
    monkeypatch.setattr(snapshots_mod, "SNAPSHOT_KEEP_MS", 24 * 3600 * 1000)
    for attr in ("VISION_BASE_URL", "VISION_API_KEY", "VISION_MODEL"):
        monkeypatch.setattr(vision, attr, "")
    monkeypatch.setattr(vision, "VISION_LOW_SCORE", 0.45)
    monkeypatch.setattr(vision, "VISION_REPLAY_SCORE", 0.55)
    monkeypatch.setattr(vision, "VISION_REPLAY_LABEL", "")
    monkeypatch.setattr(vision, "VISION_ASK_COOLDOWN_MS", 300_000)
    yield


@pytest.fixture
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    with TestClient(app_module.app) as c:
        yield c


def _live_image_commands(client):
    rows = client.get("/api/v1/commands").json().get("commands", [])
    return [r for r in rows if r.get("op") in ("capture", "image")
            and r.get("state") in ("pending", "claimed", "running")]


# ---------------------------------------------------------- 修复 1：状态理解
def test_busy_status_answer_explains_unusable_frame_and_next_action(client):
    """T6：忙态 + 画面不可用 → 说清"为什么不问"与可执行的下一步。"""
    _label(client, "occluded")
    seed_batch(client)
    sid, _rid = snap_flow(client)
    # 挂一条进行中采集并让设备领取（st=claimed/running 分支）
    busy = chat(client, "重新采集").json()
    assert busy["intent"]["action"] == "collect", busy
    claim(client, busy["command"]["request_id"])
    j = analyze(client, sid).json()
    assert j["ask_note"] == "task_busy", j          # 忙时不打断，资格判定不变
    ans = chat(client, "图像采集完成了吗").json()["answer"]
    assert "设备正在执行采集" in ans                  # 忙态事实仍在
    assert "画面可能不太可用" in ans                 # 补上"刚看的画面不可用"
    assert "暂时不询问" in ans                       # 补上"为什么不问"
    assert "取消" in ans and "重拍" in ans            # 补上可执行恢复动作


def test_busy_status_answer_without_unusable_frame_stays_plain(client):
    """没有不可用画面时不要凭空多话：只在 task_busy 资格下补提示。"""
    _label(client, "usable")
    seed_batch(client)
    _sid, _rid = snap_flow(client)
    busy = chat(client, "重新采集").json()
    claim(client, busy["command"]["request_id"])
    ans = chat(client, "图像采集完成了吗").json()["answer"]
    assert "设备正在执行采集" in ans
    assert "暂时不询问" not in ans and "画面可能不太可用" not in ans


# ---------------------------------------------------------- 修复 2：误触发与恢复
def test_second_recapture_does_not_pile_up_commands(client):
    """T7C：指令进行中再说"重拍" → 不重复下发，并给出恢复动作。"""
    _label(client, "occluded")
    seed_batch(client)
    sid, _rid = snap_flow(client)
    j = analyze(client, sid).json()
    assert j["ask"] is not None and j["ask"]["state"] == "open"
    first = chat(client, "重拍").json()
    assert first["command"] is not None and first["command"]["op"] == "image"
    assert len(_live_image_commands(client)) == 1
    second = chat(client, "重拍").json()
    assert second["intent"]["action"] == "recapture"
    assert second["command"] is None                 # 没有第二条指令
    assert "没有重复下发" in second["answer"]
    assert "取消" in second["answer"] and "等它完成" in second["answer"]
    assert len(_live_image_commands(client)) == 1   # 未堆积


def test_recapture_still_works_after_device_is_idle(client):
    """修完不能把正常重拍也挡掉：无未终结指令时照常下发（既有第8周行为）。"""
    _label(client, "occluded")
    seed_batch(client)
    sid, _rid = snap_flow(client)
    assert analyze(client, sid).json()["ask"]["state"] == "open"
    assert len(_live_image_commands(client)) == 0
    j = chat(client, "重拍").json()
    assert j["command"] is not None and "已受理" in j["answer"]
    assert len(_live_image_commands(client)) == 1
