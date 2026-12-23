"""第15周：处理重复、迟到与过期任务 —— 确定性异常序列联调脚本。

用法：
    python tools/demo_week15.py [--port 8015]

自举一个隔离服务端（临时库 + 短命令有效期 + 回放视觉结论），按固定序列注入
四类异常：重复 / 乱序 / 超时 / 服务不可用，逐条断言：

  1. 同一事件重复到达不重复提醒 / 不重复入库（批次去重、事件去重、token 幂等）；
  2. 取消 / 过期任务不复活（终态守卫 409、过期不可领取）；
  3. 任一故障能定位到具体环节（每个拦截都写 ingest_events 审计 + 中文原因）；
  4. 服务不可用期间不上演假成功；恢复后补传观测仍可作为历史记录（新接收时刻）。

退出码 0 = 全部通过。本脚本是"三课联调"的共同用例执行端：
故障环节与修复分工记录在 docs/week15-exception-sequence.md。
"""
import argparse
import io
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from PIL import Image

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

SERVER_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVER_DIR))   # 直连同一个库做"历史留档"的实证断言
import commands  # noqa: E402   # 生产同一状态机，用于确定性注入"执行超时"
import db  # noqa: E402
HOST = "127.0.0.1"
# 每个场景一台设备：claim 按 MAC 取"最早一条 pending"，场景共用一台设备
# 会互相串（S2/S3 会领到 S1 的 ping），这也是 command_sim 既有的做法。
MAC_A = "94:A9:90:1C:6F:D1"   # S1 重复下发
MAC_B = "94:A9:90:1C:6F:D2"   # S2 取消后不复活
MAC_C = "94:A9:90:1C:6F:D3"   # S3 过期不执行
MAC_D = "94:A9:90:1C:6F:D4"   # S9 图像指令 + 提醒重放
MAC_E = "94:A9:90:1C:6F:D5"   # S4-S6 入库链路（服务不可用/补传/去重）
MAC_G = "94:A9:90:1C:6F:D7"   # S13 执行超时
BOOT = "W15B1"
FW = "0.15.0"
INGEST = "w15-ingest-token"
CTL = "w15-control-token"

DEFAULT_PORT = 8015


def free_port():
    s = socket.socket()
    s.bind((HOST, 0))
    p = s.getsockname()[1]
    s.close()
    return p


def dark_png():
    im = Image.new("L", (96, 96), 6)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


class Server:
    """自举的隔离 uvicorn 实例：可杀可起，用于"服务不可用 → 恢复"的联调。"""

    def __init__(self, port, db_path, snap_dir, ttl_ms=2000):
        self.port = port
        self.proc = None
        self.env = dict(os.environ)
        self.env.update({
            "TELEMETRY_DB": db_path,
            "SNAPSHOT_DIR": snap_dir,
            "INGEST_TOKEN": INGEST,
            "CONTROL_TOKEN": CTL,
            "COMMAND_TTL_MS": str(ttl_ms),        # 短有效期：过期场景不等待 30s
            "VISION_REPLAY_LABEL": "occluded",    # 回放结论固定"遮挡"：询问必开
            "VISION_REPLAY_SCORE": "0.55",
            "PYTHONIOENCODING": "utf-8",
        })

    def start(self):
        cmd = [sys.executable, "-m", "uvicorn", "app:app",
               "--host", HOST, "--port", str(self.port)]
        self.proc = subprocess.Popen(
            cmd, cwd=str(SERVER_DIR), env=self.env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return self

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        self.proc = None

    def wait_health(self, timeout=20):
        t0 = time.time()
        while time.time() - t0 < timeout:
            try:
                if httpx.get("http://%s:%d/health" % (HOST, self.port),
                             timeout=1.5).status_code == 200:
                    return True
            except Exception:
                pass
            time.sleep(0.25)
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=0)
    args = ap.parse_args()
    port = args.port or free_port()

    tmp = Path(tempfile.mkdtemp(prefix="week15-"))
    db_path = str(tmp / "t.db")
    snap_dir = str(tmp / "snaps")
    base = "http://%s:%d" % (HOST, port)
    srv = Server(port, db_path, snap_dir)

    c = httpx.Client(base_url=base, timeout=10.0)
    ih = {"X-Ingest-Token": INGEST}
    ch = {"X-Control-Token": CTL, "Content-Type": "application/json"}

    failed, total = [], [0]

    def check(name, cond, extra=""):
        total[0] += 1
        print(("PASS  " if cond else "FAIL  ") + name + ("  " + extra if extra else ""))
        if not cond:
            failed.append(name)

    def ingest_body(boot=BOOT, seqs=(0, 1, 2), t0=1000):
        return {
            "device_mac": MAC_E, "boot_id": boot, "fw_version": FW,
            "ntp_synced": True, "ntp_sync_age_s": 5,
            "dropped_since_last": 0,
            "readings": [
                {"seq": s, "t_device_ms": t0 + i * 100,
                 "ax": 0.01 * i, "ay": -0.02 * i, "az": 1.0, "spl_db": 40.0 + i}
                for i, s in enumerate(seqs)
            ],
        }

    def claim(mac=MAC_A):
        return c.post("/api/v1/commands/claim",
                      content="%s|%s|%s" % (mac, BOOT, FW), headers=ih)

    def create(op, token, mac=MAC_A, params=None):
        body = {"device_mac": mac, "op": op, "client_token": token}
        if params is not None:
            body["params"] = params
        return c.post("/api/v1/commands", json=body, headers=ch)

    try:
        # ---- 0 可用 ----
        check("S0 服务端可达 /health", srv.start().wait_health())

        # ---- S1 重复下发：同一 client_token 只产生一条指令 ----
        r1 = create("ping", "w15-t1")
        r2 = create("ping", "w15-t1")
        check("S1 首次下发 201", r1.status_code == 201 and not r1.json()["deduped"])
        check("S1 同 token 重发 200 去重",
              r2.status_code == 200 and r2.json()["deduped"]
              and r2.json()["command"]["request_id"] == r1.json()["command"]["request_id"])
        stats = c.get("/api/v1/commands?op=ping&state=pending").json()["stats"]
        check("S1 库里只有一条 ping", stats["pending"] == 1,
              "pending=%d" % stats["pending"])

        # ---- S2 取消后不复活 ----
        rid2 = create("ping", "w15-t2", mac=MAC_B).json()["command"]["request_id"]
        can = c.post("/api/v1/commands/%s/cancel" % rid2, headers=ch)
        check("S2 撤销成功", can.status_code == 200)
        cl = claim(mac=MAC_B)
        check("S2 撤销后领不到", cl.status_code == 200 and cl.text == "none")
        late = c.post("/api/v1/commands/%s/result" % rid2,
                      json={"state": "done", "boot_id": BOOT}, headers=ih)
        check("S2 迟到 done 回执被拒",
              late.status_code == 409
              and late.json()["error"]["code"] == "already_terminal")
        st2 = c.get("/api/v1/commands/%s" % rid2).json()["command"]["state"]
        check("S2 状态保持 cancelled（不复活）", st2 == "cancelled")

        # ---- S3 过期不执行（COMMAND_TTL_MS=2s）----
        rid3 = create("capture", "w15-t3", mac=MAC_C,
                      params={"n": 5, "interval_ms": 50}).json()["command"]["request_id"]
        st3 = "pending"
        for _ in range(40):                       # 最多等 6s
            st3 = c.get("/api/v1/commands/%s" % rid3).json()["command"]["state"]
            if st3 == "expired":
                break
            time.sleep(0.15)
        check("S3 TTL 过后过期", st3 == "expired", "state=%s" % st3)
        cl3 = claim(mac=MAC_C)
        check("S3 过期指令不可再领取", cl3.text == "none")
        late3 = c.post("/api/v1/commands/%s/result" % rid3,
                       json={"state": "done", "boot_id": BOOT}, headers=ih)
        check("S3 过期后迟到回执被拒",
              late3.status_code == 409
              and late3.json()["error"]["code"] == "already_terminal")

        # ---- S4 服务不可用：不上演假成功 ----
        baseline = int(time.time() * 1000)   # 停服前基准：恢复后的接收时刻必须晚于它
        srv.stop()
        check("S4 服务已停止", srv.proc is None)
        body_s4 = ingest_body(seqs=(0, 1, 2))
        threw = False
        try:
            c.post("/api/v1/ingest", json=body_s4, headers=ih)
        except Exception:
            threw = True                         # 连接被拒 = 失败如实暴露
        check("S4 停机期间上传失败而非假成功", threw)

        # ---- S5 恢复后补传：观测仍可作为历史记录 ----
        check("S5 重启服务", srv.start().wait_health())
        rs5 = c.post("/api/v1/ingest", json=body_s4, headers=ih)
        check("S5 补传入库 201（此前未落库，非去重）",
              rs5.status_code == 201 and rs5.json()["deduped"] is False,
              "batch_id=%s" % rs5.json().get("batch_id"))
        check("S5 接收时刻是恢复后的新值（晚于停服基准）",
              rs5.json()["t_server_recv_ms"] >= baseline,
              "recv=%d baseline=%d" % (rs5.json()["t_server_recv_ms"], baseline))

        # ---- S6 重复批次去重（应答丢失后的重发）----
        rs6 = c.post("/api/v1/ingest", json=body_s4, headers=ih)
        j6 = rs6.json()
        check("S6 重发去重 201 + X-Deduped",
              rs6.status_code == 201 and j6["deduped"] is True
              and rs6.headers.get("x-deduped") == "1"
              and j6["batch_id"] == rs5.json()["batch_id"]
              and j6["n_readings"] == 3)
        st6 = c.get("/api/v1/status").json()
        check("S6 批次与读数不重复入库",
              st6["total_batches"] == 1 and st6["total_readings"] == 3)

        # ---- S7 批内乱序 ----
        rs7 = c.post("/api/v1/ingest",
                     json=ingest_body(boot="W15-OOO", seqs=(0, 2, 1)), headers=ih)
        check("S7 批内乱序 400 seq_out_of_order",
              rs7.status_code == 400
              and rs7.json()["detail"]["code"] == "seq_out_of_order")

        # ---- S8 跨批相交（应答丢失后的盲重传：旧段+新段）----
        # 联调修复前整批 409 seq_regressed，新 seq 随旧段一起被丢、
        # 固件因非 201 不推进缓冲而永久重试。现在按 seq 增量落库。
        c.post("/api/v1/ingest",
               json=ingest_body(boot="W15-OVL", seqs=(0, 1)), headers=ih)
        rs8 = c.post("/api/v1/ingest",
                     json=ingest_body(boot="W15-OVL", seqs=(1, 2), t0=500),
                     headers=ih)
        check("S8 相交投递返回 201 + partial（固件可推进缓冲）",
              rs8.status_code == 201 and rs8.json()["partial"] is True,
              "code=%d body=%s" % (rs8.status_code, rs8.text[:120]))
        check("S8 旧 seq 跳过、新 seq 落库（1 跳过 / 1 新增）",
              rs8.json()["n_skipped"] == 1 and rs8.json()["n_accepted"] == 1,
              "skipped=%s accepted=%s" % (rs8.json().get("n_skipped"),
                                          rs8.json().get("n_accepted")))
        q8 = c.get("/api/v1/readings?limit=100").json()["readings"]
        seq8 = sorted(x["seq"] for x in q8 if x["boot_id"] == "W15-OVL")
        check("S8 相交后同一 seq 不出现两次", seq8 == [0, 1, 2],
              "seq=%s" % seq8)

        # ---- S9 提醒重放去重：同一画面被 analyze 两次只问一次 ----
        ri = create("image", "w15-img1", mac=MAC_D).json()["command"]["request_id"]
        cli = claim(mac=MAC_D)
        upload_ok = (
            cli.status_code == 200 and ri in cli.text
            and c.post("/api/v1/commands/%s/image" % ri, content=dark_png(),
                       headers={**ih, "X-Device-Mac": MAC_D, "X-Boot-Id": BOOT,
                                "Content-Type": "image/png"}).status_code == 200)
        check("S9 图像上传成功", upload_ok)
        c.post("/api/v1/commands/%s/result" % ri,
               json={"state": "done", "boot_id": BOOT}, headers=ih)
        sid = c.get("/api/v1/snapshots").json()["snapshots"][0]["id"]
        an1 = c.post("/api/v1/snapshots/%d/analyze" % sid,
                     json={"task": "usability"}, headers=ch).json()
        an2 = c.post("/api/v1/snapshots/%d/analyze" % sid,
                     json={"task": "usability"}, headers=ch).json()
        ask1 = an1.get("ask")
        ask2 = an2.get("ask")
        pending = c.get("/api/v1/asks?pending=1").json()["asks"]
        ev = c.get("/api/v1/reminders/events?limit=5").json()["events"]
        fire = next((e for e in ev if e["event_key"] == "snapshot:%d" % sid), None)
        check("S9 首次 analyze 触发询问", ask1 is not None and ask1["state"] == "open")
        check("S9 同一画面重放不重复触发",
              ask2 is not None and ask2["id"] == ask1["id"]
              and len(pending) == 1,
              "pending=%d" % len(pending))
        check("S9 提醒 fire_count 只增一次",
              fire is not None and fire["fire_count"] == 1,
              "fire_count=%s" % (fire and fire["fire_count"]))

        # ---- S11 迟到观测不倒退远端状态（联合回归：远端状态侧）----
        # 真实顺序：设备刚上报一次有效定位（3 秒前），随后断网期间那批 10 分钟前
        # 采到的 no_fix 才补传到达。当前状态必须仍是 success，不得退回 failed，
        # 但那条旧观测必须留在历史里（补传的观测仍可作为历史记录）。
        t_now = int(time.time() * 1000)
        MAC_F = "94:A9:90:1C:6F:D6"
        backfill_old = {
            "device_mac": MAC_F, "boot_id": BOOT, "fw_version": FW,
            "ntp_synced": True, "ntp_sync_age_s": 5,
            "dropped_since_last": 0,
            "sources": [
                {"source": "gnss", "state": "no_fix", "t_obs_ms": t_now - 600_000,
                 "replay": False},
            ],
            "readings": [{"seq": 0, "t_device_ms": 0, "ax": 0.0, "ay": 0.0,
                          "az": 1.0}],
        }
        fresh_ok = {
            "device_mac": MAC_F, "boot_id": BOOT, "fw_version": FW,
            "ntp_synced": True, "ntp_sync_age_s": 5,
            "dropped_since_last": 0,
            "sources": [
                {"source": "gnss", "state": "ok", "t_obs_ms": t_now - 3_000,
                 "raw": {"lat": 31.2304, "lon": 121.4737}, "replay": False},
            ],
            "readings": [{"seq": 0, "t_device_ms": 100, "ax": 0.0, "ay": 0.0,
                          "az": 1.0}],
        }
        c.post("/api/v1/ingest", json=fresh_ok, headers=ih)      # 新观测先到
        c.post("/api/v1/ingest", json=backfill_old, headers=ih)  # 旧观测后到
        sj = c.get("/api/v1/devices/%s/sources" % MAC_F).json()
        g = sj["source_states"]["gnss"]
        check("S11 迟到的旧观测不倒退当前状态", g["status"] == "success",
              "status=%s" % g["status"])
        check("S11 年龄按当前观测算（不是补传的 600s）",
              g["age_ms"] is not None and g["age_ms"] < 60_000,
              "age_ms=%s" % g["age_ms"])
        # 历史留档：直接查库确认那条迟到观测确实落地（不靠答复文案自证）
        _db = db.connect(db_path)
        n_ev = _db.execute(
            "SELECT COUNT(*) AS n FROM source_events WHERE device_mac=?",
            (MAC_F,)).fetchone()["n"]
        n_old = _db.execute(
            "SELECT COUNT(*) AS n FROM source_events WHERE device_mac=?"
            " AND state='no_fix'", (MAC_F,)).fetchone()["n"]
        _db.close()
        check("S11 旧观测仍作为历史留档（库里确有 2 条）", n_ev == 2,
              "事件数=%d" % n_ev)
        check("S11 迟到的 no_fix 未被丢弃", n_old == 1, "no_fix 条数=%d" % n_old)

        # ---- S12 联合回归：迟到补传 → 模型分析 → 实体反馈（重复表态不重复生效）----
        # 同一画面重复 analyze 只产生一个 ask（S9），此处接着验证"实体反馈"侧：
        # 同一个 ask 重复表态必须被终态守卫拒绝，且反馈只记一条有效结论。
        if ask1 is not None:
            d1 = c.post("/api/v1/snapshots/%d/ask" % sid,
                        json={"decision": "ignore"}, headers=ch)
            d2 = c.post("/api/v1/snapshots/%d/ask" % sid,
                        json={"decision": "confirm"}, headers=ch)
            fb = c.get("/api/v1/reminders/feedback?limit=20").json()["feedback"]
            mine = [f for f in fb if f.get("round_id") == "ask:%d" % ask1["id"]]
            check("S12 首次表态成功", d1.status_code == 200, "code=%d" % d1.status_code)
            check("S12 重复表态被终态守卫拒绝（不重复生效）",
                  d2.status_code == 409, "code=%d" % d2.status_code)
            check("S12 重复表态不写第二条反馈", len(mine) == 1,
                  "反馈条数=%d" % len(mine))
        else:
            check("S12 跳过（本轮无 ask）", False, "ask 未产生，无法验证反馈链路")

        # ---- S13 真正的"执行超时"注入（与 S3 的 TTL 领取过期明确区分）----
        # claim → running(progress=0) → 静默超过 timeout_ms → timeout 终态
        # → 迟到 done 被拒。用生产同一个 sweep() 把 now 推到截止之后，
        # 确定性，不 sleep 撞时序。
        rid13 = create("ping", "w15-t13", mac=MAC_G).json()["command"]["request_id"]
        claim(mac=MAC_G)
        pr13 = c.post("/api/v1/commands/%s/result" % rid13,
                      json={"state": "running", "progress": 0, "boot_id": BOOT},
                      headers=ih)
        st13a = c.get("/api/v1/commands/%s" % rid13).json()["command"]["state"]
        check("S13 领取后进入 RUNNING（progress=0）",
              pr13.status_code == 200 and st13a == "running",
              "code=%d state=%s" % (pr13.status_code, st13a))
        _c13 = db.connect(db_path)
        _r13 = _c13.execute(
            "SELECT t_last_event_ms, timeout_ms FROM commands WHERE request_id=?",
            (rid13,)).fetchone()
        moved13 = commands.sweep(
            _c13, now=_r13["t_last_event_ms"] + _r13["timeout_ms"] + 1)
        _c13.close()
        check("S13 静默由 sweep 结算成 timeout 终态",
              any(r == rid13 and to == "timeout" for r, _f, to in moved13),
              "moved=%s" % (moved13,))
        st13 = c.get("/api/v1/commands/%s" % rid13).json()["command"]["state"]
        check("S13 界面读到的状态是 timeout", st13 == "timeout", "state=%s" % st13)
        late13 = c.post("/api/v1/commands/%s/result" % rid13,
                        json={"state": "done", "boot_id": BOOT}, headers=ih)
        check("S13 超时后迟到的 done 被终态守卫拒绝",
              late13.status_code == 409,
              "code=%d" % late13.status_code)
        check("S13 timeout 不复活",
              c.get("/api/v1/commands/%s" % rid13).json()["command"]["state"]
              == "timeout")

        # ---- S10 故障定位一览（环节 + 负责修复的课）----
        evs = c.get("/api/v1/ingest/events?limit=20").json()["events"]
        kinds = [e["kind"] for e in evs]
        check("S10 所有拦截都留痕可定位", "deduped" in kinds
              and "seq_out_of_order" in kinds and "partial_overlap" in kinds,
              "kinds=%s" % sorted(set(kinds)))
        check("S10 拦截记录带可读原因",
              all(e.get("detail") for e in evs[:8]))

        print("\n==== 故障定位一览（联调记录见 docs/week15-exception-sequence.md）====")
        rows = [
            ("S1 重复下发", "重复", "服务端指令幂等键 (client_token)", "服务端课"),
            ("S2 取消后迟到回执", "迟到", "指令状态机终态守卫 (already_terminal)", "服务端课"),
            ("S3 过期后执行/回执", "过期", "命令有效期 sweep + 终态守卫", "服务端课"),
            ("S4 服务不可用", "不可用", "连接被拒如实暴露；无假成功", "端侧课(重试)+服务端课(留痕)"),
            ("S5 恢复后补传", "补传", "观测按新接收时刻留档（历史）", "服务端课"),
            ("S6 重复批次", "重复", "批次去重键 (mac,boot,stream,seq 范围)", "服务端课"),
            ("S7 批内乱序", "乱序", "批内 seq 单调性守卫 (seq_out_of_order)", "服务端课"),
            ("S8 跨批相交", "重复/补传", "按 seq 增量落库 (seen_seqs, partial_overlap)", "服务端课"),
            ("S9 提醒重放", "重复", "提醒门去重 (dedup_replay, fire_count)", "服务端课(界面课展示)"),
            ("S11 迟到旧观测", "迟到/乱序", "来源事件按观测时刻取当前 (sources._last_event)", "服务端课"),
            ("S12 重复表态", "重复", "询问终态守卫 (ask_not_open) + 反馈只记有效结论", "服务端课(界面课展示)"),
            ("S13 执行超时", "超时", "RUNNING 静默 sweep→timeout + 终态守卫", "服务端课"),
        ]
        for name, kind, link, owner in rows:
            print("  %-26s %-5s 定位=%s  修复=%s" % (name, kind, link, owner))

    finally:
        srv.stop()
        c.close()
        shutil.rmtree(tmp, ignore_errors=True)

    print("\n共 %d 项检查，%d 项失败" % (total[0], len(failed)))
    if failed:
        print("失败项：")
        for f in failed:
            print("  -", f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())