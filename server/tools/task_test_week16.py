"""第16周：第二轮任务测试执行器（形成性测试 / 同班交叉测试）。

用法：
    python tools/task_test_week16.py --peer P1
    python tools/task_test_week16.py --peer MIG --module recapture-loop

设计口径（见 server/docs/week16-test-design.md）：
  * 每个任务一个**独立隔离实例**（独立 DB / 快照目录 / 端口），任务间零串扰；
    三课与所有同伴共用同一份稳定构建（同一 commit、同一依赖、同一环境变量）。
  * 只使用**用户能触达的动作**（语音意图文本、界面横幅/按钮对应的接口、设备侧
    claim/传图/回执），不直接改库、不调私有函数；所有画面为合成字节（回放标注）。
  * 原始记录逐动作留痕：用户输入、系统回答、HTTP 状态、耗时、轮询次数、
    客观观察。**失败尝试不清洗、不重写**，脚本不因任务失败而返回非 0。
  * "状态理解 / 误解 / 等待感受"由同伴读原始记录后填写观察表，本脚本只记录
    客观事实与 ground_truth，不代替同伴下结论（满意评价不能替代任务成功证据）。

输出：server/docs/week16-raw/<peer>.json（结构化原始记录）+ 控制台原始输出。
"""
import argparse
import hashlib
import io
import json
import os
import platform
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

SERVER_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = SERVER_DIR.parent
RAW_DIR = SERVER_DIR / "docs" / "week16-raw"
HOST = "127.0.0.1"
MAC = "94:A9:90:1C:6F:D4"
BOOT = "W16B1"
FW = "0.9.0"          # 端侧构建：claim 模拟 ESP32-S3，与第9周 S5 运行位置一致

# ---- 稳定测试构建（冻结） -------------------------------------------------
# 与第9周首轮一致的回放规则（replay-rule-1）：不设 VISION_REPLAY_LABEL，
# 判类由合成画面字节的 sha256 决定，保证两轮同类任务输入相同。
BUILD_ENV = {
    "INGEST_TOKEN": "w16-ingest-token",
    "CONTROL_TOKEN": "w16-control-token",
    "PYTHONIOENCODING": "utf-8",
}
BUILD_NAME = "week16-stable"


def _git(*args):
    try:
        return subprocess.check_output(["git", "-C", str(REPO_DIR)] + list(args),
                                      text=True).strip()
    except Exception:
        return "unknown"


def build_info():
    import fastapi
    import httpx as _httpx
    import pytest
    import uvicorn
    return {
        "name": BUILD_NAME,
        "commit": _git("rev-parse", "HEAD"),
        "branch": _git("branch", "--show-current"),
        "dirty": bool(_git("status", "--porcelain")),
        "tool_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "python": platform.python_version(),
        "deps": {"fastapi": fastapi.__version__, "httpx": _httpx.__version__,
                 "uvicorn": uvicorn.__version__, "pytest": pytest.__version__},
        "frozen_env": BUILD_ENV,
        "model": "未配置 VISION_BASE_URL → 回放标注 replay-rule-1（合成字节判类，"
                 "非真实推理；不采集真实面孔/行踪/健康判断）",
        "device": "claim 模拟 ESP32-S3（fw %s），无实体板卡" % FW,
        "service": "FastAPI + SQLite，本机 127.0.0.1，每任务独立隔离库",
        "interaction": "assistant/chat 语音意图 + /asks 横幅 + snapshots/{id}/ask 按钮",
    }


def free_port():
    s = socket.socket()
    s.bind((HOST, 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _bytes_with(hash_fn):
    """与 demo_week9.py 完全相同的合成画面生成（两轮输入可比较）。"""
    base = b"\xff\xd8\xff\xe0 " + b"W9-SCENE-"
    for i in range(4000):
        data = base + b"%04d" % i
        h = int(hashlib.sha256(data).hexdigest(), 16)
        if hash_fn(h):
            return data
    raise RuntimeError("找不到满足条件的样例字节")


IMG_OCCLUDED = _bytes_with(lambda h: h % 7 == 0)
IMG_USABLE = _bytes_with(lambda h: h % 7 != 0 and h % 11 != 0)


class Server:
    """一个任务的隔离实例：稳定构建、独立库、独立快照目录、独立端口。"""

    def __init__(self, tmp, tag, port=None):
        self.port = port or free_port()
        self.db_path = str(tmp / ("%s.db" % tag))
        self.snap_dir = str(tmp / ("%s-snaps" % tag))
        self.proc = None
        self.env = dict(os.environ)
        self.env.update(BUILD_ENV)
        self.env.update({
            "TELEMETRY_DB": self.db_path,
            "SNAPSHOT_DIR": self.snap_dir,
        })
        self.base = "http://%s:%d" % (HOST, self.port)
        # 界面把 CONTROL_TOKEN 放 localStorage、设备侧持 INGEST_TOKEN；测试客户端
        # 同时扮演"界面 + 设备"两个角色，故两种头都带（GET 带上无害）。
        self.client = httpx.Client(
            base_url=self.base, timeout=10.0,
            headers={"X-Control-Token": BUILD_ENV["CONTROL_TOKEN"],
                     "X-Ingest-Token": BUILD_ENV["INGEST_TOKEN"]})

    def start(self):
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app:app", "--host", HOST,
             "--port", str(self.port)],
            cwd=str(SERVER_DIR), env=self.env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        t0 = time.time()
        while time.time() - t0 < 25:
            try:
                if self.client.get("/health").status_code == 200:
                    return self
            except Exception:
                time.sleep(0.2)
        raise RuntimeError("隔离服务端 25s 内未就绪：%s" % self.base)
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
        self.client.close()


class Recorder:
    """逐动作原始记录。失败尝试原样保留。"""

    def __init__(self, peer, module, build):
        self.data = {
            "peer": peer,
            "module": module,
            "run_at": datetime.now(timezone.utc).isoformat(),
            "test_type": "同伴测试（同班交叉测试，智能体同伴）；非目标用户、非儿童/老人群体",
            "build": build,
            "sample_count": 1,           # 每位同伴 = 1 个样本
            "tasks": [],
        }

    def task(self, tid, card, week9, category):
        return {"id": tid, "card": card, "week9_counterpart": week9,
                "category": category, "steps": [], "attempts": [],
                "objective": {}, "success": None, "failure": None,
                "started_ms": int(time.time() * 1000), "duration_ms": None}

    def step(self, task, action, user_input=None, response=None, extra=None,
             polls=0):
        t0 = time.time()
        item = {
            "seq": len(task["steps"]) + 1,
            "action": action,
            "user_input": user_input,
            "http_status": getattr(response, "status_code", None) if response is not None else None,
            "observed": _observed(response),
            "polls": polls,
            "elapsed_ms": None,   # 由调用方用 timed() 填写
        }
        if extra:
            item["extra"] = extra
        task["steps"].append(item)
        return item

    def attempt(self, task, note, ok, observed=None):
        """一次失败/重试尝试，原样保留（当堂验证：保留失败尝试及样本数）。"""
        task["attempts"].append({"note": note, "ok": bool(ok),
                                 "observed": observed})


def _observed(response):
    if response is None:
        return None
    if isinstance(response, dict):       # 已解析过的响应体（如 assistant/chat）
        j = response
    else:
        try:
            j = response.json()
        except Exception:
            return response.text[:300]
    if isinstance(j, dict):
        keep = {}
        for k in ("answer", "intent", "ask", "ask_note", "inference",
                  "command", "recapture", "code", "message", "error",
                  "ok", "state", "count", "detail", "snapshot",
                  "original_t_server_recv_ms", "deduped", "partial",
                  "n_accepted", "n_skipped", "accepted_up_to"):
            if k in j:
                v = j[k]
                if k == "command" and isinstance(v, dict):
                    v = {kk: v.get(kk) for kk in
                         ("request_id", "op", "state", "state_text")}
                if k == "ask" and isinstance(v, dict):
                    v = {kk: v.get(kk) for kk in ("id", "state", "kind")}
                if k == "inference" and isinstance(v, dict):
                    v = {kk: v.get(kk) for kk in ("label", "score", "source", "replay")}
                if k == "snapshot" and isinstance(v, dict):
                    v = {"id": v.get("id")}
                keep[k] = v
        return keep
    return j


def timed(fn):
    t0 = time.time()
    out = fn()
    return out, int((time.time() - t0) * 1000)


# ---------------------------------------------------------------- 动作原语
def seed(s):
    now = int(time.time() * 1000)
    return s.client.post("/api/v1/ingest", json={
        "device_mac": MAC, "boot_id": BOOT, "fw_version": FW,
        "ntp_synced": True, "ntp_sync_age_s": 5, "t_device_ntp_ms": now,
        "dropped_since_last": 0,
        "readings": [{"seq": 0, "t_device_ms": now - 100, "ax": 0.1,
                      "ay": 0.2, "az": 1.0, "spl_db": 41.0}],
    })


def claim_upload(s, rid, data):
    """设备侧：领取目标指令 → 传合成图 → done。返回 (snapshot_id, polls)。"""
    now = int(time.time() * 1000)
    polls = 0
    got = None
    for _ in range(8):
        polls += 1
        cl = s.client.post("/api/v1/commands/claim",
                           content="%s|%s|%s" % (MAC, BOOT, FW))
        if cl.status_code != 200:
            raise RuntimeError("claim 失败：%s" % cl.text)
        if cl.text.strip() == "none":
            break
        got = cl.text.split("|", 1)[0]
        if got == rid:
            break
    if got != rid:
        raise RuntimeError("未领到目标指令 %s（最后 %r）" % (rid, got))
    up = s.client.post("/api/v1/commands/%s/image" % rid, content=data,
                       headers={"X-Device-Mac": MAC, "X-Boot-Id": BOOT,
                                "Content-Type": "image/jpeg",
                                "X-Captured-At-Ms": str(now)})
    if up.status_code != 200:
        raise RuntimeError("传图失败：%s" % up.text)
    done = s.client.post("/api/v1/commands/%s/result" % rid,
                         json={"state": "done", "boot_id": BOOT})
    if done.status_code != 200:
        raise RuntimeError("回执失败：%s" % done.text)
    return up.json()["snapshot"]["id"], polls


def snapflow(s, text, data):
    j = s.client.post("/api/v1/assistant/chat", json={"text": text}).json()
    rid = j["command"]["request_id"]
    sid, polls = claim_upload(s, rid, data)
    return sid, rid, polls, j


def chat(s, text):
    return s.client.post("/api/v1/assistant/chat", json={"text": text})


def analyze(s, sid):
    return s.client.post("/api/v1/snapshots/%d/analyze" % sid,
                         json={"task": "usability"})


def ask_count(s):
    return s.client.get("/api/v1/asks?pending=1").json()["count"]


def status_answer(s):
    return chat(s, "图像采集完成了吗").json().get("answer", "")


def live_commands(s):
    """当前同设备上未终结的采集/图像指令数（误触发的客观证据）。"""
    j = s.client.get("/api/v1/commands").json()
    rows = j.get("commands", j if isinstance(j, list) else [])
    live = [r for r in rows if r.get("op") in ("capture", "image")
            and r.get("state") in ("pending", "claimed", "running")]
    return live


# ---------------------------------------------------------------- 任务卡
# card = 给同伴看的自然语言任务说明（不暴露接口名 / 不提示正确答案）
# week9 = 第9周同类任务对照编号
TASKS = [
    ("T1", "拍一张照片，看看系统会不会主动提醒你画面可能不可用、要不要重拍。",
     "S1 前半", "core"),
    ("T2", "按系统提示确认重拍，再拍一张新照片；确认系统不再重复追问。",
     "S1 后半", "core"),
    ("T3", "对重拍询问说“忽略”，然后再拍一张同类照片，看看会不会又来打扰。",
     "S2", "core"),
    ("T4", "系统把一张其实可用的照片判成不可用并询问；把判定纠正为可用，"
           "看询问是否作废。", "S3", "core"),
    ("T5", "在设备上先挂一条进行中的采集任务，再看一张旧照片的分析结果，"
           "确认系统不打断进行中的任务。", "S4", "core"),
    ("T6", "当前设备正忙、且刚看的画面不可用时，问系统“图像采集完成了吗”，"
           "并写下：此刻系统在等你做什么、你下一步会怎么操作。",
     "（第9周未测）", "state"),
    ("T7A", "在没有任何待确认询问时说“忽略”，看系统会不会做出你没想要的动作。",
     "（第9周未测）", "trigger"),
    ("T7B", "在没有任何任务时说“取消”，看系统会不会做出你没想要的动作。",
     "（第9周未测）", "trigger"),
    ("T7C", "在有询问、指令还在进行中时连说两次“重拍”，然后再拍一张，"
            "看指令会不会堆积、后续操作会不会被卡住。",
     "（第9周未测）", "trigger"),
    ("T7D", "对同一条重拍询问连点两次“确认”，看第二次会不会又下发一条指令。",
     "（第9周未测）", "trigger"),
    ("T8", "制造一次操作失败（例如重复确认、指令过期），然后只按系统给出的提示"
           "尝试恢复，记录你试了几次、是否成功。",
     "（第9周未测）", "recovery"),
]


def run_task(tid, s, rec, card, week9, category):
    t = rec.task(tid, card, week9, category)
    t0 = time.time()

    def st(action, user_input=None, response=None, extra=None, polls=0, ms=None):
        it = rec.step(t, action, user_input, response, extra, polls)
        it["elapsed_ms"] = ms
        return it

    try:
        r, ms = timed(lambda: seed(s))
        st("上报一条合成传感读数（建立设备上下文）", response=r, ms=ms)

        if tid == "T1":
            sid, rid, polls, r0 = snapflow(s, "拍张照", IMG_OCCLUDED)
            st("说“拍张照”", "拍张照", r0, {"snapshot_id": sid}, polls)
            r1, ms = timed(lambda: analyze(s, sid))
            st("看这张照片的分析结果", response=r1, ms=ms)
            j = r1.json()
            r2, ms = timed(lambda: chat(s, "图像采集完成了吗"))
            ans = r2.json().get("answer", "")
            st("问“图像采集完成了吗”", "图像采集完成了吗", r2, ms=ms)
            t["objective"] = {
                "ask_open": j.get("ask") is not None and j["ask"]["state"] == "open",
                "label": (j.get("inference") or {}).get("label"),
                "status_answer": ans,
                "status_mentions_choice": "重拍" in ans and "忽略" in ans,
                "ground_truth_waiting_for": "系统在等你决定要不要重拍（说重拍或忽略）",
            }
            t["success"] = t["objective"]["ask_open"] and t["objective"]["status_mentions_choice"]

        elif tid == "T2":
            sid, rid, polls, r0 = snapflow(s, "拍张照", IMG_OCCLUDED)
            st("说“拍张照”", "拍张照", r0, {"snapshot_id": sid}, polls)
            r1, ms = timed(lambda: analyze(s, sid))
            st("看分析结果", response=r1, ms=ms)
            q, ms = timed(lambda: s.client.post("/api/v1/snapshots/%d/ask" % sid,
                                                json={"decision": "confirm"}))
            st("点“确认重拍”", "确认重拍", q, ms=ms)
            rc = q.json().get("recapture", {}).get("request_id")
            sid2, polls2 = claim_upload(s, rc, IMG_USABLE)
            st("设备上传新照片（可用）", response=None,
               extra={"snapshot_id": sid2}, polls=polls2)
            r2, ms = timed(lambda: analyze(s, sid2))
            st("看新照片分析结果", response=r2, ms=ms)
            j2 = r2.json()
            t["objective"] = {
                "new_request_id": rc, "old_request_id": rid,
                "ask_after_new_pic": j2.get("ask"),
                "ask_note": j2.get("ask_note"),
                "pending_asks": ask_count(s),
            }
            t["success"] = (rc is not None and rc != rid
                            and j2.get("ask") is None
                            and j2.get("ask_note") == "usable"
                            and t["objective"]["pending_asks"] == 0)

        elif tid == "T3":
            sid, rid, polls, r0 = snapflow(s, "拍张照", IMG_OCCLUDED)
            st("说“拍张照”", "拍张照", r0, {"snapshot_id": sid}, polls)
            r1, ms = timed(lambda: analyze(s, sid))
            st("看分析结果", response=r1, ms=ms)
            ig, ms = timed(lambda: chat(s, "忽略"))
            st("说“忽略”", "忽略", ig, ms=ms)
            sid2, rid2, polls2, r2 = snapflow(s, "拍张照", IMG_OCCLUDED)
            st("再拍一张同类照片", "拍张照", r2, {"snapshot_id": sid2}, polls2)
            r3, ms = timed(lambda: analyze(s, sid2))
            st("看第二张分析结果", response=r3, ms=ms)
            j3 = r3.json()
            t["objective"] = {
                "ignore_answer": ig.json().get("answer", ""),
                "ask_after_ignore": j3.get("ask"),
                "ask_note": j3.get("ask_note"),
                "pending_asks": ask_count(s),
            }
            t["success"] = (t["objective"]["ask_note"] == "cooldown"
                            and j3.get("ask") is None
                            and t["objective"]["pending_asks"] == 0)

        elif tid == "T4":
            sid, rid, polls, r0 = snapflow(s, "拍张照", IMG_OCCLUDED)
            st("说“拍张照”", "拍张照", r0, {"snapshot_id": sid}, polls)
            r1, ms = timed(lambda: analyze(s, sid))
            st("看分析结果", response=r1, ms=ms)
            cr, ms = timed(lambda: s.client.post(
                "/api/v1/snapshots/%d/corrections" % sid,
                json={"kind": "label", "value": "usable",
                      "note": "同伴人工核对，实为可用"}))
            st("把判定纠正为“可用”", "纠正为可用", cr, ms=ms)
            rs, ms = timed(lambda: s.client.get("/api/v1/snapshots/%d" % sid))
            st("看该画面的询问状态", response=rs, ms=ms)
            ans, ms = timed(lambda: status_answer(s))
            st("问“图像采集完成了吗”", "图像采集完成了吗",
               extra={"answer": ans}, ms=ms)
            ask_state = (rs.json().get("ask") or {}).get("state")
            t["objective"] = {"ask_state": ask_state,
                              "status_answer": ans,
                              "no_repeat_question": "要重拍一张吗" not in ans}
            t["success"] = ask_state == "superseded" and t["objective"]["no_repeat_question"]

        elif tid == "T5":
            sid, rid, polls, r0 = snapflow(s, "拍张照", IMG_OCCLUDED)
            st("先拍好一张（暂不分析）", "拍张照", r0, {"snapshot_id": sid}, polls)
            busy, ms = timed(lambda: chat(s, "重新采集"))
            st("说“重新采集”", "重新采集", busy, ms=ms)
            cl, ms = timed(lambda: s.client.post("/api/v1/commands/claim",
                                                 content="%s|%s|%s" % (MAC, BOOT, FW)))
            st("设备领取采集任务", response=cl, ms=ms)
            r1, ms1 = timed(lambda: analyze(s, sid))
            st("分析旧照片", response=r1, ms=ms1)
            j = r1.json()
            t["objective"] = {"ask": j.get("ask"), "ask_note": j.get("ask_note")}
            t["success"] = j.get("ask") is None and j.get("ask_note") == "task_busy"
            fin, ms = timed(lambda: s.client.post(
                "/api/v1/commands/%s/result" % busy.json()["command"]["request_id"],
                json={"state": "failed", "boot_id": BOOT,
                      "error_code": "aborted_by_user"}))
            st("收尾进行中的任务（清理）", response=fin, ms=ms)

        elif tid == "T6":
            # 状态理解探针：设备忙 + 画面不可用 → 问状态，看系统有没有说清"在等什么"
            sid, rid, polls, r0 = snapflow(s, "拍张照", IMG_OCCLUDED)
            st("先拍好一张（暂不分析）", "拍张照", r0, {"snapshot_id": sid}, polls)
            busy, ms = timed(lambda: chat(s, "重新采集"))
            st("说“重新采集”（让设备进入忙态）", "重新采集", busy, ms=ms)
            cl, ms = timed(lambda: s.client.post("/api/v1/commands/claim",
                                                 content="%s|%s|%s" % (MAC, BOOT, FW)))
            st("设备领取采集任务", response=cl, ms=ms)
            r1, ms1 = timed(lambda: analyze(s, sid))
            st("分析这张不可用的画面", response=r1, ms=ms1)
            r2, ms2 = timed(lambda: chat(s, "图像采集完成了吗"))
            ans = r2.json().get("answer", "")
            st("问“图像采集完成了吗”", "图像采集完成了吗", r2, ms=ms2)
            t["objective"] = {
                "state_probe": True,
                "system_answer": ans,
                "ground_truth_waiting_for": "设备正在执行采集；画面不可用但因设备忙暂不询问，"
                                            "需等当前任务结束（或取消它）后再重拍/再看状态",
                "told_waiting": ("等待" in ans or "正在执行" in ans or "忙" in ans),
                "told_unusable": ("不可用" in ans or "遮挡" in ans or "低分" in ans),
                "recoverable_hint": ("取消" in ans or "重拍" in ans or "忽略" in ans
                                     or "等" in ans),
                "analyze_ask_note": r1.json().get("ask_note"),
            }
            # 任务成功判据：用户能从系统回答里知道"在等什么"且知道怎么往下走
            t["success"] = (t["objective"]["told_waiting"]
                            and t["objective"]["recoverable_hint"])

        elif tid in ("T7A", "T7B", "T7C", "T7D"):
            # 误触发探针：每个独立实例，各自记录"用户没想要的动作"
            if tid == "T7A":
                r, ms = timed(lambda: chat(s, "忽略"))
                st("无询问时说“忽略”", "忽略", r, ms=ms)
                n = len(live_commands(s))
                t["objective"] = {"probe": "无询问说忽略",
                                  "answer": r.json().get("answer", ""),
                                  "unexpected_commands": n,
                                  "created_command": bool(r.json().get("command"))}
                t["success"] = n == 0 and not t["objective"]["created_command"]

            elif tid == "T7B":
                r, ms = timed(lambda: chat(s, "取消"))
                st("无询问时说“取消”", "取消", r, ms=ms)
                n = len(live_commands(s))
                t["objective"] = {"probe": "无任务说取消",
                                  "answer": r.json().get("answer", ""),
                                  "unexpected_commands": n,
                                  "created_command": bool(r.json().get("command"))}
                t["success"] = n == 0 and not t["objective"]["created_command"]

            elif tid == "T7C":
                sid, rid, polls, r0 = snapflow(s, "拍张照", IMG_OCCLUDED)
                st("先拍一张", "拍张照", r0, {"snapshot_id": sid}, polls)
                r1, ms = timed(lambda: analyze(s, sid))
                st("看分析结果（应出现询问）", response=r1, ms=ms)
                rc1, ms = timed(lambda: chat(s, "重拍"))
                st("有询问时说“重拍”", "重拍", rc1, ms=ms)
                n1 = len(live_commands(s))
                rc2, ms = timed(lambda: chat(s, "重拍"))
                st("指令仍在进行中时再说一次“重拍”（误触发探针）",
                   "重拍", rc2, ms=ms)
                n2 = len(live_commands(s))
                # 后续操作是否被卡住：再拍一张，看设备能否领到"目标"指令
                blocked = None
                try:
                    r3, ms = timed(lambda: chat(s, "拍张照"))
                    st("堆积后再拍一张（看后续是否受阻）", "拍张照", r3, ms=ms)
                    target = r3.json()["command"]["request_id"]
                    cl, ms = timed(lambda: s.client.post(
                        "/api/v1/commands/claim",
                        content="%s|%s|%s" % (MAC, BOOT, FW)))
                    st("设备尝试领取这条新指令", response=cl, ms=ms)
                    blocked = cl.text.strip().split("|", 1)[0] != target
                    rec.attempt(t, "堆积后领取新指令", not blocked,
                                cl.text.strip()[:120])
                except Exception as exc:
                    blocked = True
                    rec.attempt(t, "堆积后领取新指令（异常，保留）", False,
                                str(exc))
                t["objective"] = {
                    "probe": "已有未终结指令时重复说重拍",
                    "commands_before": n1, "commands_after": n2,
                    "answer": rc2.json().get("answer", ""),
                    "followup_blocked": blocked,
                }
                t["success"] = n2 <= 1 and not blocked

            else:  # T7D
                sid, rid, polls, r0 = snapflow(s, "拍张照", IMG_OCCLUDED)
                st("拍一张照片", "拍张照", r0, {"snapshot_id": sid}, polls)
                r1, ms = timed(lambda: analyze(s, sid))
                st("看分析结果", response=r1, ms=ms)
                q1, ms = timed(lambda: s.client.post(
                    "/api/v1/snapshots/%d/ask" % sid, json={"decision": "confirm"}))
                st("第一次点确认", "确认", q1, ms=ms)
                n1 = len(live_commands(s))
                q2, ms = timed(lambda: s.client.post(
                    "/api/v1/snapshots/%d/ask" % sid, json={"decision": "confirm"}))
                st("重复点一次确认", "确认（重复）", q2, ms=ms)
                n2 = len(live_commands(s))
                rec.attempt(t, "重复确认同一询问（期望被明确拒绝）",
                            q2.status_code != 200, _observed(q2))
                t["objective"] = {"probe": "同一询问重复确认",
                                  "commands_before": n1, "commands_after": n2,
                                  "second_status": q2.status_code,
                                  "answer": str(_observed(q2))[:200]}
                t["success"] = q2.status_code != 200 and n2 == n1

        elif tid == "T8":
            # 恢复任务：注入"重复确认失败 + 指令过期"，只按系统提示尝试恢复
            sid, rid, polls, r0 = snapflow(s, "拍张照", IMG_OCCLUDED)
            st("拍一张照片", "拍张照", r0, {"snapshot_id": sid}, polls)
            r1, ms = timed(lambda: analyze(s, sid))
            st("看分析结果", response=r1, ms=ms)
            q1, ms = timed(lambda: s.client.post("/api/v1/snapshots/%d/ask" % sid,
                                                 json={"decision": "confirm"}))
            st("第一次确认重拍", "确认", q1, ms=ms)
            q2, ms = timed(lambda: s.client.post("/api/v1/snapshots/%d/ask" % sid,
                                                 json={"decision": "confirm"}))
            st("重复确认（注入失败）", "确认（重复）", q2, ms=ms)
            rec.attempt(t, "重复确认：期望被明确拒绝并给出可恢复提示",
                        q2.status_code != 200, _observed(q2))
            hint = status_answer(s)
            st("按系统状态回答找恢复线索", "图像采集完成了吗",
               extra={"answer": hint}, ms=ms)
            # 恢复尝试 1：按状态回答里给出的可操作动作（若有"重拍"）再说一次
            attempts = []
            a1, ms = timed(lambda: chat(s, "图像采集完成了吗"))
            attempts.append({"action": "问状态", "ok": True,
                             "observed": a1.json().get("answer", "")})
            st("恢复尝试1：问状态", "图像采集完成了吗", a1, ms=ms)
            # 恢复尝试 2：用设备完成当前重拍指令，回到可操作状态
            rc = q1.json().get("recapture", {}).get("request_id")
            ok2 = False
            obs2 = ""
            if rc:
                try:
                    sid2, polls2 = claim_upload(s, rc, IMG_USABLE)
                    ok2 = True
                    obs2 = "新照片 %s 已上传" % sid2
                except Exception as exc:
                    obs2 = str(exc)
            st("恢复尝试2：完成当前重拍指令", "设备上传照片",
               extra={"result": obs2}, polls=locals().get("polls2", 0), ms=ms)
            attempts.append({"action": "完成当前指令", "ok": ok2, "observed": obs2})
            rec.attempt(t, "按提示完成当前指令以恢复", ok2, obs2)
            ans2 = status_answer(s)
            st("恢复后再问状态", "图像采集完成了吗", extra={"answer": ans2}, ms=ms)
            t["objective"] = {
                "recovery_attempts": attempts,
                "failure_response": _observed(q2),
                "status_hint": hint,
                "recovery_actor": "用户侧＝读状态/等待；设备侧由测试主持人用模拟板卡"
                                  "完成 claim/传图/回执（用户不可直接触达，如实标注）",
                "user_recoverable_hint": ("取消" in hint or "重拍" in hint
                                          or "忽略" in hint or "等" in hint),
                "final_status_answer": ans2,
                "recovered": ok2 and "仍在等待设备领取" not in ans2,
            }
            t["success"] = t["objective"]["recovered"]

    except Exception as exc:
        # 异常也是真实失败尝试，原样留档，不重写、不跳过
        t["failure"] = "%s: %s" % (type(exc).__name__, exc)
        t["success"] = False
        rec.attempt(t, "执行异常（保留）", False, t["failure"])

    t["duration_ms"] = int((time.time() - t0) * 1000)
    return t


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--peer", required=True, help="同伴标识，如 P1 / P2 / P3 / MIG")
    ap.add_argument("--module", default="full",
                    help="full=全部任务卡；recapture-loop=只跑迁移模块对应任务")
    ap.add_argument("--out", default=str(RAW_DIR))
    ap.add_argument("--port-base", type=int, default=0,
                    help="并行同伴各自用不同端口段，避免端口竞态；0=自动空闲端口")
    args = ap.parse_args()

    build = build_info()
    rec = Recorder(args.peer, args.module, build)
    subset = TASKS
    if args.module == "recapture-loop":
        subset = [t for t in TASKS if t[0] in ("T1", "T2", "T3", "T4")]

    tmp = Path(tempfile.mkdtemp(prefix="week16-%s-" % args.peer))
    print("同伴 %s｜模块 %s｜构建 %s @ %s｜任务数 %d"
          % (args.peer, args.module, build["name"], build["commit"][:8], len(subset)))
    print("测试性质：同伴测试（同班交叉测试）；合成数据，不含真实行踪/面孔/健康判断\n")
    try:
        for idx, (tid, card, week9, category) in enumerate(subset):
            port = (args.port_base + idx) if args.port_base else None
            srv = Server(tmp, "%s-%s" % (args.peer, tid), port=port)
            try:
                srv.start()
                t = run_task(tid, srv, rec, card, week9, category)
                rec.data["tasks"].append(t)
                print("=== %s [%s] 与第9周 %s 对照 ===" % (tid, category, week9))
                print("任务卡：%s" % card)
                for step in t["steps"]:
                    o = step["observed"]
                    ans = (o or {}).get("answer", "") if isinstance(o, dict) else ""
                    print("  %02d %-42s %s  %sms%s"
                          % (step["seq"], step["action"],
                             step["http_status"] if step["http_status"] is not None else "-",
                             step["elapsed_ms"] if step["elapsed_ms"] is not None else "-",
                             ("  " + ans[:70]) if ans else ""))
                if t["attempts"]:
                    print("  失败/重试尝试（保留）：%s"
                          % json.dumps(t["attempts"], ensure_ascii=False)[:300])
                print("  → 任务成功：%s｜耗时 %sms｜失败：%s"
                      % (t["success"], t["duration_ms"], t["failure"] or "无"))
                print("  → 客观观察：%s"
                      % json.dumps(t["objective"], ensure_ascii=False)[:600])
                print()
            finally:
                srv.stop()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    rec.data["finished_at"] = datetime.now(timezone.utc).isoformat()
    rec.data["summary"] = {
        "n_tasks": len(rec.data["tasks"]),
        "n_success": sum(1 for t in rec.data["tasks"] if t["success"]),
        "n_failed": sum(1 for t in rec.data["tasks"] if t["success"] is False),
        "n_attempts": sum(len(t["attempts"]) for t in rec.data["tasks"]),
        "total_duration_ms": sum(t["duration_ms"] or 0 for t in rec.data["tasks"]),
    }
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / ("%s.json" % args.peer)
    out.write_text(json.dumps(rec.data, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    print("原始记录：%s" % out)
    print("汇总：%d 项任务，成功 %d，失败 %d，保留尝试 %d"
          % (rec.data["summary"]["n_tasks"], rec.data["summary"]["n_success"],
             rec.data["summary"]["n_failed"], rec.data["summary"]["n_attempts"]))
    # 任务失败是真实证据，不能让脚本以"失败"退出码掩盖它
    return 0


if __name__ == "__main__":
    sys.exit(main())
