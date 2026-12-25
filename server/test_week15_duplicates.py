"""第15周验证：处理重复、迟到与过期任务。
（事件去重 / 请求关联 / 命令有效期 / 取消结果优先级）

本周问题：网络恢复后旧命令到达，系统会不会再次提醒或执行已经取消的任务？

覆盖（对应当堂验证）：
  1. 同一事件重复到达不重复提醒 / 不重复入库：
     - 同一批次（同流、同 seq 范围）投递两次 → 第二次去重返回首达那条；
     - 同一 client_token 重复下发 → 200 去重，库里只有一条指令；
     - 同一提醒事件重放 → fire_count 只增一次（配合 test_remind 既有覆盖，这里补一层）；
  2. 取消/过期任务不复活：
     - 撤销后迟到回执 → 409 already_terminal，状态保持 cancelled；
     - 过期后不可再领取、迟到回执被终态守卫拒绝；
     - 执行超时后迟到的 done 无法把 timeout 改写成成功；
  3. 任一故障能定位到具体环节：
     - 批内乱序 → 400 seq_out_of_order；跨批相交 → 增量补录并留痕 partial_overlap；
     - 每次拦截都写 ingest_events 审计，可通过 GET /api/v1/ingest/events 反查；
  4. 补传观测仍可作为历史记录（不重叠的迟到批次照常入库，观测时刻保留）；
  5. 联调修复：按 seq 增量落库，盲重传"旧段+新段"不丢新样本，
     范围相同但内容不同的补传不被误判成重复。

时间一律用可注入的假时钟（换掉 commands.now_ms），不 sleep。
"""

import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent))
import app as app_module  # noqa: E402
import commands  # noqa: E402
import db  # noqa: E402
import remind  # noqa: E402
import sources  # noqa: E402

MAC = "94:A9:90:1C:6F:D4"
BOOT = "W150001"
FW = "0.15.0"


class Clock:
    """假时钟。advance() 就是"时间过去了"，测试因此不必真的等。"""

    def __init__(self):
        self.t = int(time.time() * 1000)

    def ms(self):
        return self.t

    def advance(self, ms):
        self.t += int(ms)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def dbpath(tmp_path):
    return str(tmp_path / "t.db")


@pytest.fixture
def client(dbpath, monkeypatch, clock):
    monkeypatch.setattr(app_module, "DB_PATH", dbpath)
    monkeypatch.setattr(commands, "now_ms", clock.ms)
    with TestClient(app_module.app) as c:
        yield c


@pytest.fixture
def conn(client, dbpath):
    """直连同一个库：用来断言"表里到底有几行"与直接驱动底层状态机。"""
    c = db.connect(dbpath)
    yield c
    c.close()


# ---------------------------------------------------------------- 工具
def batch(boot_id=BOOT, seqs=(0, 1, 2), rid=None, ntp=True, age=5, dropped=0,
          mac=MAC, t0=1000, step=100):
    b = {
        "device_mac": mac,
        "boot_id": boot_id,
        "fw_version": FW,
        "ntp_synced": ntp,
        "ntp_sync_age_s": age if ntp else None,
        "t_device_ntp_ms": int(time.time() * 1000) if ntp else None,
        "dropped_since_last": dropped,
        "readings": [
            {
                "seq": s,
                "t_device_ms": t0 + i * step,
                "ax": 0.01 * i,
                "ay": -0.02 * i,
                "az": 1.0,
                "spl_db": 40.0 + i,
            }
            for i, s in enumerate(seqs)
        ],
    }
    if rid is not None:
        b["request_id"] = rid
    return b


def post_cmd(client, op="capture", params=None, token=None, mac=MAC):
    body = {"device_mac": mac, "op": op}
    if params is not None:
        body["params"] = params
    if token is not None:
        body["client_token"] = token
    return client.post("/api/v1/commands", json=body)


def do_claim(client, mac=MAC, boot=BOOT, fw=FW):
    return client.post("/api/v1/commands/claim",
                       content="%s|%s|%s" % (mac, boot, fw))


def post_result(client, rid, state, boot=BOOT, mac=MAC, **kw):
    body = {"state": state, "boot_id": boot, "device_mac": mac}
    body.update(kw)
    return client.post("/api/v1/commands/%s/result" % rid, json=body)


def get_cmd(client, rid):
    r = client.get("/api/v1/commands/%s" % rid)
    assert r.status_code == 200, r.text
    return r.json()["command"]


# ================================================================ 1. 事件去重
class TestIngestDedup:
    """采集链路（第1周起）的重复投递：同一批次只入库一次。"""

    def test_duplicate_batch_is_deduped(self, client):
        body = batch(seqs=(0, 1, 2))
        r1 = client.post("/api/v1/ingest", json=body)
        assert r1.status_code == 201, r1.text
        assert r1.json()["deduped"] is False
        r2 = client.post("/api/v1/ingest", json=body)
        assert r2.status_code == 201, r2.text
        j = r2.json()
        assert j["deduped"] is True
        assert r2.headers.get("x-deduped") == "1"
        assert j["batch_id"] == r1.json()["batch_id"], "去重必须返回首达那条"
        st = client.get("/api/v1/status").json()
        assert st["total_batches"] == 1
        assert st["total_readings"] == 3, "重复投递不得产生第二份数据"

    def test_duplicate_keeps_original_meta(self, client):
        """迟到补发即使带着更新的元数据，也不覆盖首达记录。"""
        client.post("/api/v1/ingest", json=batch(seqs=(0, 1), ntp=True, age=5))
        r2 = client.post("/api/v1/ingest",
                         json=batch(seqs=(0, 1), ntp=True, age=999, dropped=7))
        assert r2.status_code == 201 and r2.json()["deduped"] is True
        rows = client.get("/api/v1/batches").json()["batches"]
        assert len(rows) == 1
        assert rows[0]["ntp_sync_age_s"] == 5, "首达记录的字段不能被迟到者覆盖"
        assert rows[0]["dropped_since_last"] == 0

    def test_dedup_returns_correlation_of_original(self, client):
        """请求关联：重发方能凭 batch_id / original_t_server_recv_ms 对上首达记录。"""
        r1 = client.post("/api/v1/ingest", json=batch(seqs=(0, 1, 2)))
        recv1 = r1.json()["t_server_recv_ms"]
        r2 = client.post("/api/v1/ingest", json=batch(seqs=(0, 1, 2)))
        j = r2.json()
        assert j["batch_id"] == r1.json()["batch_id"]
        assert j["original_t_server_recv_ms"] == recv1
        assert j["n_readings"] == 3

    def test_command_samples_dedup_not_double_linked(self, client):
        """指令采集样本的重复投递不重复挂到指令上（n_samples 只加一次）。"""
        rid = client.post("/api/v1/commands", json={
            "device_mac": MAC, "op": "capture",
            "params": {"n": 3, "interval_ms": 50},
        }).json()["command"]["request_id"]
        assert do_claim(client).status_code == 200
        b = batch(seqs=(0, 1, 2), rid=rid, t0=0, step=50)
        r1 = client.post("/api/v1/ingest", json=b)
        assert r1.status_code == 201
        r2 = client.post("/api/v1/ingest", json=b)
        assert r2.json()["deduped"] is True, r2.text
        cmd = get_cmd(client, rid)
        assert cmd["n_samples"] == 3, "重复投递不得把 n_samples 累加成 6"


class TestSourceEventDedup:
    """来源事件是独立观测：事件级去重（同一观测重放只记一行），
    但批次被去重时携带的来源事件照常落地，迟到的不同观测照常入库。"""

    def test_duplicate_source_event_recorded_once(self, client, conn):
        t0 = int(time.time() * 1000)
        body = batch(seqs=(0, 1), boot_id="B-SRC")
        body["sources"] = [
            {"source": "gnss", "state": "ok", "t_obs_ms": t0 - 5000,
             "raw": {"lat": 31.2, "lon": 121.4}, "replay": False},
        ]
        r1 = client.post("/api/v1/ingest", json=body)
        assert r1.status_code == 201, r1.text
        assert r1.json()["n_sources"] == 1 and r1.json()["n_sources_inserted"] == 1
        # 批次重复投递（应答丢失重发）：批次去重，但来源事件走事件级去重
        r2 = client.post("/api/v1/ingest", json=body)
        assert r2.status_code == 201 and r2.json()["deduped"] is True
        assert r2.json()["n_sources_inserted"] == 0, "同一观测重放不重复落库"
        n = conn.execute("SELECT COUNT(*) AS n FROM source_events").fetchone()["n"]
        assert n == 1, "来源事件只能有一行（首达者留档）"
        ev = client.get("/api/v1/ingest/events").json()["events"]
        assert any(e["kind"] == "source_deduped" for e in ev), \
            "重放的来源事件要留痕（拦截可见）"
        # 迟到但不同的观测（no_fix，另一时刻）照常落库 = 补传观测仍可作为历史记录
        body2 = batch(seqs=(0, 1), boot_id="B-SRC2")
        body2["sources"] = [
            {"source": "gnss", "state": "no_fix", "t_obs_ms": t0 - 3000,
             "replay": False},
        ]
        r3 = client.post("/api/v1/ingest", json=body2)
        assert r3.status_code == 201 and r3.json()["n_sources_inserted"] == 1
        n2 = conn.execute("SELECT COUNT(*) AS n FROM source_events").fetchone()["n"]
        assert n2 == 2


# ================================================================ 3. 乱序 / 相交
class TestIngestOutOfOrder:
    """注入乱序：要么拒绝留痕（重复段），要么当历史收下（整体迟到不重叠）。"""

    def test_within_batch_out_of_order_rejected(self, client):
        r = client.post("/api/v1/ingest",
                        json=batch(boot_id="B2", seqs=(0, 2, 1)))
        assert r.status_code == 400, r.text
        assert r.json()["detail"]["code"] == "seq_out_of_order"
        assert client.get("/api/v1/status").json()["total_readings"] == 0, \
            "被拒的批次不能留下任何数据"
        ev = client.get("/api/v1/ingest/events").json()["events"]
        assert ev and ev[0]["kind"] == "seq_out_of_order"

    def _seqs(self, client):
        return sorted(x["seq"] for x in
                      client.get("/api/v1/readings").json()["readings"])

    def test_cross_batch_overlap_incremental(self, client):
        """相交投递：旧 seq 不重复、新 seq 照常落库，返回 201 让设备推进缓冲。

        联调修复前这里整批 409 seq_regressed，新样本随旧段一起被丢掉。
        """
        client.post("/api/v1/ingest", json=batch(boot_id="B3", seqs=(0, 1)))
        r = client.post("/api/v1/ingest",
                        json=batch(boot_id="B3", seqs=(1, 2), t0=500))
        assert r.status_code == 201, r.text
        j = r.json()
        assert j["partial"] is True
        assert j["n_skipped"] == 1 and j["n_accepted"] == 1
        assert self._seqs(client) == [0, 1, 2]
        assert client.get("/api/v1/status").json()["total_readings"] == 3
        ev = client.get("/api/v1/ingest/events").json()["events"]
        assert ev[0]["kind"] == "partial_overlap" and ev[0]["detail"]

    def test_blind_retransmit_never_loses_new_samples(self, client):
        """P0-1 回归：应答丢失后设备盲重传"旧段+新段"的连续区间。

        审核老师构造的序列：首传 0..4，重发 2..6 / 4..8 / 6..10。
        修复前相交即 409，seq=5 永久丢失且固件缓冲不推进。
        """
        assert client.post(
            "/api/v1/ingest",
            json=batch(boot_id="BR", seqs=tuple(range(0, 5)))).status_code == 201
        for lo in (2, 4, 6):
            r = client.post("/api/v1/ingest",
                            json=batch(boot_id="BR", seqs=tuple(range(lo, lo + 5))))
            assert r.status_code == 201, (lo, r.text)
        assert self._seqs(client) == list(range(0, 11)), self._seqs(client)
        assert client.get("/api/v1/status").json()["total_readings"] == 11

    def test_same_range_different_content_is_not_deduped(self, client):
        """P0-2 回归：min/max 相同但内容不同，补传必须补齐中间样本。"""
        assert client.post("/api/v1/ingest",
                           json=batch(boot_id="NC", seqs=(0, 1, 5))).status_code == 201
        r = client.post("/api/v1/ingest",
                        json=batch(boot_id="NC", seqs=tuple(range(0, 6))))
        assert r.status_code == 201, r.text
        assert r.json()["deduped"] is False and r.json()["partial"] is True
        assert r.json()["n_skipped"] == 3 and r.json()["n_accepted"] == 3
        assert self._seqs(client) == [0, 1, 2, 3, 4, 5], self._seqs(client)

    def test_pure_retransmit_returns_201_to_let_firmware_advance(self, client):
        """纯重复投递也回 201：固件只在 201 时推进缓冲，4xx 会让它永久重试旧段。"""
        client.post("/api/v1/ingest", json=batch(boot_id="PR", seqs=(0, 1, 2)))
        r = client.post("/api/v1/ingest", json=batch(boot_id="PR", seqs=(1, 2)))
        assert r.status_code == 201, r.text
        assert r.json()["deduped"] is True and r.json()["n_accepted"] == 0
        assert r.json()["accepted_up_to"] == 2
        assert client.get("/api/v1/status").json()["total_readings"] == 3

    def test_late_nonoverlap_accepted_as_history(self, client):
        """乱序补传但完全不重叠：旧段照常入库作历史，观测时刻保留、接收时刻是新值。"""
        now0 = int(time.time() * 1000)
        r1 = client.post("/api/v1/ingest",
                         json=batch(boot_id="B4", seqs=(10, 11), t0=10_000))
        assert r1.status_code == 201
        r2 = client.post("/api/v1/ingest",
                         json=batch(boot_id="B4", seqs=(0, 1), t0=0))
        assert r2.status_code == 201, r2.text
        q = client.get("/api/v1/readings").json()
        assert q["count"] == 4
        older = [x for x in q["readings"] if x["seq"] in (0, 1)]
        assert older and older[0]["t_device_ms"] == 0, "观测时刻必须保留原值"
        assert older[0]["t_server_recv_ms"] >= now0, "接收时刻是服务端真实新值"


# ================================================================ 审计可见
class TestIngestEventsAudit:
    def test_all_rejections_are_visible(self, client):
        client.post("/api/v1/ingest", json=batch(seqs=(0, 1)))
        client.post("/api/v1/ingest", json=batch(seqs=(0, 1)))       # dup
        client.post("/api/v1/ingest",
                    json=batch(boot_id="B2", seqs=(1, 0)))           # 乱序
        client.post("/api/v1/ingest",
                    json=batch(boot_id="B3", seqs=(2, 3), t0=0))
        client.post("/api/v1/ingest",
                    json=batch(boot_id="B3", seqs=(3, 4), t0=0))     # 相交
        j = client.get("/api/v1/ingest/events").json()
        kinds = [e["kind"] for e in j["events"]]
        assert kinds == ["partial_overlap", "seq_out_of_order", "deduped"], kinds
        assert all(e["device_mac"] == MAC for e in j["events"])
        e = j["events"][0]
        assert e["seq_first"] is not None and e["seq_last"] is not None
        assert e["detail"], "每条拦截都必须有可读原因"


# ================================================================ 2. 取消/过期不复活
class TestCommandNoRevival:
    def test_cancelled_never_revives(self, client):
        rid = post_cmd(client, op="ping").json()["command"]["request_id"]
        c = client.post("/api/v1/commands/%s/cancel" % rid)
        assert c.status_code == 200
        assert get_cmd(client, rid)["state"] == "cancelled"
        # 设备重启后"旧命令到达"：领不到已撤销的，回执也被终态守卫拒绝
        cl = do_claim(client, boot="W159999")
        assert cl.status_code == 200 and cl.text == "none"
        r = post_result(client, rid, "done", boot="W159999")
        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == "already_terminal"
        assert get_cmd(client, rid)["state"] == "cancelled", "取消的任务不得复活"

    def test_expired_not_claimable_not_executable(self, client, clock):
        rid = post_cmd(client, op="ping").json()["command"]["request_id"]
        assert get_cmd(client, rid)["state"] == "pending"
        clock.advance(31_000)  # ping ttl=30s
        assert get_cmd(client, rid)["state"] == "expired", "读取时惰性结算"
        assert do_claim(client).text == "none", "过期指令不得再被领取执行"
        r = post_result(client, rid, "done")
        assert r.status_code == 409 and r.json()["error"]["code"] == "already_terminal"
        assert get_cmd(client, rid)["state"] == "expired"

    def test_rejected_late_receipt_is_auditable(self, client):
        """审核意见：控制链路的拒收也要留痕，否则"任一故障可定位"只覆盖一半链路。"""
        rid = post_cmd(client, op="ping").json()["command"]["request_id"]
        client.post("/api/v1/commands/%s/cancel" % rid)
        assert post_result(client, rid, "done").status_code == 409
        ev = get_cmd(client, rid)["events"]
        rejected = [e for e in ev if e["actor"] == "rejected"]
        assert len(rejected) == 1, "拒收必须写进 command_events，不能只在响应里"
        assert rejected[0]["detail"]["code"] == "already_terminal"
        assert rejected[0]["from_state"] == rejected[0]["to_state"] == "cancelled", \
            "留痕是注记，绝不能改动状态"

    def test_expired_never_emitted_without_any_read(self, client, clock):
        """审核意见：不经过任何读接口，直接推过 TTL 后立刻 claim。

        上一条先调 get_cmd()（读接口内部会 sweep），过期早已结算，于是
        claim() 里的 sweep() 形同虚设——注释掉它也全过。这里把 claim 作为
        过期后的**第一个**动作，专门守住"领取前必须结算"这条防线。
        """
        rid = post_cmd(client, op="ping").json()["command"]["request_id"]
        clock.advance(commands.OPS["ping"]["ttl_ms"] + 1)
        assert do_claim(client).text == "none", "过期指令绝不能被发出去"
        assert get_cmd(client, rid)["state"] == "expired"
        assert post_result(client, rid, "done").status_code == 409

    def test_timeout_then_late_done_rejected(self, client, clock):
        rid = post_cmd(client, op="ping").json()["command"]["request_id"]
        assert do_claim(client).status_code == 200
        # running 是"执行中静默"路径：领了、报了开始、然后彻底没动静 —— 直接判超时
        # （claimed 静默会先重排队，那是另一条路，见阶段12坑3的口径）。
        assert post_result(client, rid, "running", progress=0).status_code == 200
        clock.advance(11_000)  # ping timeout=10s
        assert get_cmd(client, rid)["state"] == "timeout"
        r = post_result(client, rid, "done")
        assert r.status_code == 409 and r.json()["error"]["code"] == "already_terminal"
        assert get_cmd(client, rid)["state"] == "timeout", "超时不能被迟到的成功改写成 done"

    def test_out_of_order_progress_rejected(self, client):
        rid = post_cmd(client, op="capture", params={"n": 10, "interval_ms": 50}) \
            .json()["command"]["request_id"]
        assert do_claim(client).status_code == 200
        assert post_result(client, rid, "running", progress=50).status_code == 200
        r = post_result(client, rid, "running", progress=40)
        assert r.status_code == 409, r.text
        assert r.json()["error"]["code"] == "progress_regressed", \
            "进度回退 = 回执乱序或重放旧数据，必须暴露"

    def test_same_token_deduped(self, client):
        """请求关联：断网重发带同一 client_token → 返回原指令，不产生第二条。"""
        r1 = post_cmd(client, op="ping", token="tok-fixed-1")
        r2 = post_cmd(client, op="ping", token="tok-fixed-1")
        assert (r1.status_code, r1.json()["deduped"]) == (201, False)
        assert (r2.status_code, r2.json()["deduped"]) == (200, True)
        assert r2.json()["command"]["request_id"] == r1.json()["command"]["request_id"]
        st = client.get("/api/v1/commands").json()["stats"]
        assert st["pending"] == 1, "库里必须只有一条指令"


# ================================================================ 1. 提醒去重
class TestReminderDedup:
    def test_same_event_replay_not_refired(self, conn, clock):
        """同一提醒事件重放：fire_count 只增一次，第二次不新增触发。"""
        remind.ensure_schema(conn)
        event_key = "snapshot:99"
        g1 = remind.gate(conn, MAC, "vision_ask", event_key, now=clock.ms())
        assert g1 == {"fire": True, "reason": "ok"}
        remind.mark_fired(conn, MAC, "vision_ask", event_key,
                          note="ask:1", now=clock.ms())
        clock.advance(10_000)  # 重放窗口（60s）内再次到达
        g2 = remind.gate(conn, MAC, "vision_ask", event_key, now=clock.ms())
        assert g2 == {"fire": False, "reason": "dedup_replay"}
        row = conn.execute(
            "SELECT fire_count FROM reminder_events WHERE event_key=?",
            (event_key,),
        ).fetchone()
        assert row["fire_count"] == 1, "同一事件重放不得重复触发提醒"

    def test_replay_after_window_can_fire_again(self, conn, clock):
        """窗口外再来一次是"新事件"，允许触发——去重窗口不等于永久压制。"""
        remind.ensure_schema(conn)
        remind.mark_fired(conn, MAC, "vision_ask", "snapshot:88",
                          note="ask:1", now=clock.ms())
        clock.advance(61_000)
        g = remind.gate(conn, MAC, "vision_ask", "snapshot:88", now=clock.ms())
        assert g["fire"] is True


# ================================================================ 4. 迟到不倒退远端状态
class TestLateObservationNotRegress:
    """迟到/乱序的观测不能把"当前状态"倒退回去。

    这一条是本周主题的另一半：前面管的是"重复到达不重复落库"，
    这里管的是"迟到到达不倒退当前状态"。两者一起才叫"承受迟到响应"。
    """

    def test_late_old_observation_does_not_regress_state(self, conn, clock):
        """新观测 success 先到，旧观测 failed 才补传：当前仍是 success。"""
        now = clock.ms()
        # 刚刚观测到的有效定位
        sources.record(conn, device_mac=MAC, boot_id=BOOT, source="gnss",
                       state="ok", t_obs_ms=now - 1_000, t_recv_ms=now - 1_000)
        # 断网期间 10 分钟前采到的 no_fix，恢复后才送达
        sources.record(conn, device_mac=MAC, boot_id=BOOT, source="gnss",
                       state="no_fix", t_obs_ms=now - 600_000, t_recv_ms=now)
        st = sources.snapshot(conn, MAC, now=now)["gnss"]
        assert st["status"] == "success", "迟到的旧观测不得把当前状态倒退成 failed"
        assert st["age_ms"] == 1_000, "年龄按当前观测算，不应变成 600s"
        # 但旧观测仍作为历史留档（补传的观测仍可作为历史记录）
        n = conn.execute(
            "SELECT COUNT(*) AS n FROM source_events WHERE device_mac=?",
            (MAC,)).fetchone()["n"]
        assert n == 2, "迟到观测必须照常入库，只是不冒充当前状态"

    def test_late_new_observation_does_update_state(self, conn, clock):
        """反向：最新的观测迟到到达时，它**应该**成为当前状态。"""
        now = clock.ms()
        sources.record(conn, device_mac=MAC, boot_id=BOOT, source="gnss",
                       state="no_fix", t_obs_ms=now - 600_000, t_recv_ms=now - 600_000)
        # 更新的观测（100 秒前）此刻才送达 —— 它是更晚的事实，应接管当前状态
        sources.record(conn, device_mac=MAC, boot_id=BOOT, source="gnss",
                       state="ok", t_obs_ms=now - 100_000, t_recv_ms=now)
        st = sources.snapshot(conn, MAC, now=now)["gnss"]
        assert st["status"] in ("success", "stale") and st["reason"] is None
        assert st["last_obs_ms"] == now - 100_000

    def test_same_obs_time_real_beats_replay(self, conn, clock):
        """同一观测时刻上，真实上报优先于回放数据（回放不能盖掉真实观测）。"""
        now = clock.ms()
        t_obs = now - 2_000
        sources.record(conn, device_mac=MAC, boot_id=BOOT, source="gnss",
                       state="ok", t_obs_ms=t_obs, t_recv_ms=now - 1_000,
                       replay=True)
        sources.record(conn, device_mac=MAC, boot_id=BOOT, source="gnss",
                       state="no_fix", t_obs_ms=t_obs, t_recv_ms=now,
                       replay=False)
        st = sources.snapshot(conn, MAC, now=now)["gnss"]
        assert st["replay"] is False, "同刻真实观测应优先，不能被回放标记冒充"

    def test_same_obs_time_late_replay_does_not_override_real(self, conn, clock):
        """审核意见的反向用例：真实先到、同刻回放后到，仍不能被盖掉。

        上一条是"回放先/真实后"，任何"后到优先"的排序都能通过，测不出
        排序里的 replay ASC。这里反过来，才真正守住那条规则。
        """
        now = clock.ms()
        t_obs = now - 2_000
        sources.record(conn, device_mac=MAC, boot_id=BOOT, source="gnss",
                       state="ok", t_obs_ms=t_obs, t_recv_ms=now - 1_000,
                       replay=False)
        sources.record(conn, device_mac=MAC, boot_id=BOOT, source="gnss",
                       state="no_fix", t_obs_ms=t_obs, t_recv_ms=now,
                       replay=True)
        st = sources.snapshot(conn, MAC, now=now)["gnss"]
        assert st["replay"] is False, "后到的回放不得冒充真实观测"
        assert st["status"] == "success", "状态不得被回放的 no_fix 倒退"
        assert st["last_obs_ms"] == t_obs

    def test_same_obs_time_across_boots_are_distinct(self, conn, clock):
        """审核意见：t_obs_ms 按 uptime 计时，重启后同刻观测是两次不同观测。"""
        now = clock.ms()
        for boot, state in (("BOOT-A", "ok"), ("BOOT-B", "no_fix")):
            sources.record(conn, device_mac=MAC, boot_id=boot, source="gnss",
                           state=state, t_obs_ms=5000, t_recv_ms=now)
        n = conn.execute(
            "SELECT COUNT(*) AS n FROM source_events WHERE device_mac=?",
            (MAC,)).fetchone()["n"]
        assert n == 2, "去重键不含 boot_id 会把第二条误判成重复丢掉"