"""ESP32-S3-EYE 遥测服务端。

时间戳原则：t_server_recv_ms 是唯一权威时间。设备时间只作为"参考值"存储，
并额外算出 device_clock_skew_ms（设备时间 - 服务端时间）让偏差本身可见。
"""

import json
import os
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import assistant
import buttons
import commands
import db
import images
import voice

# 平台部署时程序目录只读，可写数据统一放 /data（平台分配的持久化目录）。
# 本地开发仍回落到 server/data，行为不变。
_DATA_ROOT = Path(os.environ.get("TELEMETRY_DATA_DIR") or "/data")
if not (os.path.isdir(str(_DATA_ROOT)) and os.access(str(_DATA_ROOT), os.W_OK)):
    _DATA_ROOT = Path(__file__).parent / "data"
DB_PATH = os.environ.get(
    "TELEMETRY_DB", str(_DATA_ROOT / "telemetry.db")
)
STATIC_DIR = Path(__file__).parent / "static"
# 照片字节落盘的位置。库里只存文件名，不存绝对路径——
# 部署换机器时数据目录可以整体搬走，绝对路径会把这件事变难。
IMAGE_DIR = Path(os.environ.get(
    "TELEMETRY_IMAGE_DIR", str(_DATA_ROOT / "images")))
# 录音字节落盘位置，口径同 IMAGE_DIR：库里只存文件名，不存绝对路径。
# 和 TELEMETRY_DB 一样支持 env 覆盖：演示/验收脚本可以用独立目录，
# 不跟正在跑的那份搅在一起。
AUDIO_DIR = Path(os.environ.get(
    "TELEMETRY_AUDIO_DIR", str(_DATA_ROOT / "audio")))
AUDIO_MAX_BYTES = voice.AUDIO_MAX_BYTES

# 单张上限：QVGA JPEG 通常 20~60KB，2MB 足够宽松，
# 又能挡住"误传一整段内存"这种把磁盘写爆的情况。
IMAGE_JPEG_MAX_BYTES = 2 * 1024 * 1024
MAX_READINGS_PER_BATCH = 500

# 入库鉴权。不设则任何能访问到该端口的人都能以任意 MAC、任意时间戳注入数据，
# "数据来源可追溯"就无从谈起。本地开发可以不设，公网部署必须先设。
INGEST_TOKEN = os.environ.get("INGEST_TOKEN")

# 采集开关的鉴权，口径同 INGEST_TOKEN。这个开关比入库更该设：一旦被外人停掉，
# 板子照样在跑、只是不再上传，界面看上去和"设备失联"一模一样——受害者察觉不到。
CONTROL_TOKEN = os.environ.get("CONTROL_TOKEN")


@asynccontextmanager
async def lifespan(_app):
    conn = db.init_db(DB_PATH)
    commands.init_schema(conn)
    buttons.init_schema(conn)   # 第3周：按键事件表（幂等建表，旧库不受影响）
    images.init_schema(conn)    # 第5周：摄像头照片表（幂等建表，旧库不受影响）
    voice.init_schema(conn)     # 第5周：语音录音/往返表（幂等建表，旧库不受影响）
    conn.close()
    if not INGEST_TOKEN:
        print(
            "[warn] 未设置 INGEST_TOKEN：/api/v1/ingest 不校验来源，"
            "任何能访问该端口的人都能以任意 MAC 注入数据。公网部署前必须设置。"
        )
    if not CONTROL_TOKEN:
        print(
            "[warn] 未设置 CONTROL_TOKEN：任何人访问 /api/v1/control 都能远停采集，"
            "而界面上只会表现为设备失联。公网部署前必须设置。"
        )
    yield


app = FastAPI(title="ESP32-S3-EYE Telemetry", version="0.1.0", lifespan=lifespan)

# 允许跨源读取：网页用 file:// 直接打开时 Origin 是字符串 "null"，
# 不带这条中间件浏览器会拦掉所有响应，页面就永远是空的。
# 只用 allow_origins 不带 allow_credentials——不涉及 Cookie，开了反而会被浏览器拒绝。
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


def get_conn():
    conn = db.connect(DB_PATH)
    try:
        yield conn
    finally:
        conn.close()


class Reading(BaseModel):
    seq: int = Field(ge=0)
    t_device_ms: int = Field(ge=0)
    ax: float | None = None
    ay: float | None = None
    az: float | None = None


class IngestBatch(BaseModel):
    device_mac: str
    boot_id: str
    # 第2周：非空表示这批样本是执行某条远程指令时采的。
    # 板端在指令回执之前先把样本走这条老路入库，于是"指令采集的数据"
    # 和"连续流数据"用同一套溯源口径（批次、seq、NTP 状态、服务端接收时刻）。
    request_id: str | None = None
    fw_version: str | None = None
    ntp_synced: bool = False
    ntp_sync_age_s: int | None = None
    t_device_ntp_ms: int | None = None
    dropped_since_last: int = Field(default=0, ge=0)
    readings: list[Reading] = Field(min_length=1, max_length=MAX_READINGS_PER_BATCH)


@app.get("/health")
def health(conn=Depends(get_conn)):
    conn.execute("SELECT 1").fetchone()
    return {"ok": True, "db": DB_PATH, "server_time_ms": int(time.time() * 1000)}


def require_ingest_token(request: Request):
    if not INGEST_TOKEN:
        return
    got = request.headers.get("x-ingest-token") or ""
    # 定时安全比较：逐字节比较会从耗时上泄漏密钥前缀
    if not secrets.compare_digest(got, INGEST_TOKEN):
        raise HTTPException(status_code=401, detail="X-Ingest-Token 缺失或不正确")


@app.post(
    "/api/v1/ingest", status_code=201, dependencies=[Depends(require_ingest_token)]
)
def ingest(batch: IngestBatch, request: Request, conn=Depends(get_conn)):
    seqs = [r.seq for r in batch.readings]
    # seq 范围由服务端从读数推导，不采信客户端上报的 seq_first/seq_last。
    # 这样即使传输途中批次被截断，缺口也会在下一次查询时真实暴露出来。
    rid = batch.request_id
    if rid is not None:
        rid = rid.strip()
        # 溯源信息必须是真实的：挂在一个不存在的指令上，比不挂更糟。
        if not commands.REQUEST_ID_RE.match(rid):
            raise HTTPException(status_code=400,
                                detail={"code": "bad_request_id",
                                        "message": "request_id 格式非法：%r" % rid})
        if commands.get_row(conn, rid) is None:
            raise HTTPException(status_code=400,
                                detail={"code": "unknown_request_id",
                                        "message": "request_id 不存在：%s" % rid})
    meta = {
        "request_id": rid,
        "device_mac": batch.device_mac.strip().upper(),
        "boot_id": batch.boot_id,
        "fw_version": batch.fw_version,
        "dropped_since_last": batch.dropped_since_last,
        "ntp_synced": batch.ntp_synced,
        "ntp_sync_age_s": batch.ntp_sync_age_s,
        "t_device_ntp_ms": batch.t_device_ntp_ms,
        "t_server_recv_ms": int(time.time() * 1000),
        "source_ip": request.client.host if request.client else None,
        "source_ua": request.headers.get("user-agent"),
        "seq_first": min(seqs),
        "seq_last": max(seqs),
        "readings": [r.model_dump() for r in batch.readings],
    }
    batch_id = db.insert_batch(conn, meta)
    if rid:
        commands.link_samples(conn, rid, batch_id, len(meta["readings"]))
    return {
        "ok": True,
        "batch_id": batch_id,
        "request_id": rid,
        "n_readings": len(meta["readings"]),
        "dropped_since_last": meta["dropped_since_last"],
        "t_server_recv_ms": meta["t_server_recv_ms"],
        "server_time_ms": int(time.time() * 1000),
    }


@app.get("/api/v1/readings")
def readings(
    since_ms: int | None = Query(default=None, description="按设备时间戳过滤（仅作参考）"),
    limit: int = Query(default=2000, ge=1, le=20000),
    device_mac: str | None = None,
    request_id: str | None = Query(default=None, description="只看某条指令采到的样本"),
    include_command_samples: bool = Query(
        default=False, description="把指令采集的样本一起返回（默认只返回连续流）"
    ),
    conn=Depends(get_conn),
):
    rows = db.query_readings(
        conn,
        since_ms=since_ms,
        limit=limit,
        device_mac=device_mac.strip().upper() if device_mac else None,
        request_id=request_id,
        include_command_samples=include_command_samples,
    )
    gaps = db.find_gaps(rows)
    last = rows[-1] if rows else None
    latest = None
    if last:
        latest = {
            "t_trust": db.trust_level(last["ntp_synced"], last["ntp_sync_age_s"]),
            "ntp_synced": bool(last["ntp_synced"]),
            "ntp_sync_age_s": last["ntp_sync_age_s"],
            "t_device_ntp_ms": last["t_device_ntp_ms"],
            "device_clock_skew_ms": (
                last["t_device_ntp_ms"] - last["t_server_recv_ms"]
                if last["t_device_ntp_ms"] is not None
                else None
            ),
        }
    # 默认过滤掉指令采集的样本，但必须把"过滤了多少"说出来：
    # 静默过滤和静默丢数据在界面上是同一件事。
    excluded = (
        0 if (request_id or include_command_samples)
        else db.count_command_samples(conn)
    )
    return {
        "ok": True,
        "server_time_ms": int(time.time() * 1000),
        "count": len(rows),
        "truncated": len(rows) == limit,
        "excluded_command_samples": excluded,
        # latest 只是"最新一条"的状态，counts 才是整个窗口的真实构成。
        # 每条样本自带 ntp_synced/ntp_sync_age_s，前端逐点打标时用行内字段。
        "trust": {"latest": latest, "counts": db.trust_counts(rows)},
        "gaps": gaps,
        "readings": rows,
    }


@app.get("/api/v1/status")
def status(conn=Depends(get_conn)):
    # 这里顺带结算指令超时。界面每 2 秒轮询一次 status，
    # 于是"到点该判超时"这件事最迟 2 秒后就会发生，不需要后台线程。
    return {"ok": True, **db.get_status(conn), "commands": commands.stats(conn)}


@app.get("/api/v1/batches")
def batches(
    limit: int = Query(default=50, ge=1, le=1000),
    conn=Depends(get_conn),
):
    rows = conn.execute(
        "SELECT * FROM batches ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    return {"ok": True, "count": len(rows), "batches": [dict(r) for r in rows]}


class ControlRequest(BaseModel):
    collect: bool
    note: str | None = None


def require_control_token(request: Request):
    if not CONTROL_TOKEN:
        return
    got = request.headers.get("x-control-token") or ""
    if not secrets.compare_digest(got, CONTROL_TOKEN):
        raise HTTPException(status_code=401, detail="X-Control-Token 缺失或不正确")


@app.get("/api/v1/control")
def control_get(conn=Depends(get_conn)):
    return {"ok": True, **db.get_control(conn)}


@app.post(
    "/api/v1/control", dependencies=[Depends(require_control_token)]
)
def control_set(payload: ControlRequest, conn=Depends(get_conn)):
    return {"ok": True, **db.set_control(conn, payload.collect, payload.note)}


@app.get("/api/v1/control/state")
def control_state(conn=Depends(get_conn)):
    """给设备轮询用。刻意返回纯文本 "1"/"0"：板端解析 JSON 要多引一个库、
    多几百字节 RAM 和一个可能失败的解析分支，而这里只有一个布尔值。
    板端把"取不到"当成"照常采集"，所以这个接口刻意不设鉴权，免得密钥配错时
    板子静默停采——那种失败在界面上看不出来，恰恰是本项目最不想要的那种。
    """
    state = "1" if db.get_control(conn)["collect"] else "0"
    return Response(content=state, media_type="text/plain")


# ============================================================ 第2周：远程采集指令
#
# 两类调用方，鉴权口径不同，理由也不同：
#   网页下发/撤销 -> CONTROL_TOKEN。这是"能改设备行为"的操作，和采集开关同级。
#   设备领取/回执 -> INGEST_TOKEN。板子上已经配了这一把，不再多配一把：
#                    多一把就多一种配错的可能，而配错的后果是指令永远发不出去。
# 领取失败不会静默：指令会停在 pending，ttl 一到就变成 expired，界面上看得见。
# 这正是我们要的失败方式——对照第1周 control/state 刻意不鉴权，因为那边的失败
# 会表现为"板子静默停采"，是看不见的。


@app.exception_handler(commands.CommandError)
async def command_error_handler(_request: Request, exc: commands.CommandError):
    """指令层的业务错误统一出口。

    错误码是给程序看的（前端据此决定要不要提示重新输入令牌），
    message 是给人看的，两者都返回，避免前端去解析中文句子。
    """
    return JSONResponse(
        status_code=exc.http_status,
        content={"ok": False, "error": {"code": exc.code, "message": exc.message}},
    )


class CommandCreate(BaseModel):
    device_mac: str
    op: str
    params: dict | None = None
    # 幂等键：一次用户意图一个 token。双击、超时重试、断网重发都带同一个 token，
    # 服务端就只会产生一条指令。防抖不能只靠前端禁用按钮——
    # 前端状态会被刷新、被多标签页、被直接 curl 绕过。
    client_token: str | None = Field(default=None, max_length=64)
    note: str | None = Field(default=None, max_length=200)


class CommandResultIn(BaseModel):
    state: str  # running | done | failed
    boot_id: str
    device_mac: str | None = None
    progress: int | None = Field(default=None, ge=0, le=100)
    error_code: str | None = Field(default=None, max_length=64)
    error_message: str | None = Field(default=None, max_length=512)
    result: dict | None = None
    samples_batch_id: int | None = None
    n_samples: int | None = Field(default=None, ge=0)
    t_device_ms: int | None = None


@app.get("/api/v1/commands/ops")
def command_ops():
    """指令清单与参数范围。前端按这个渲染表单，不另抄一份范围——
    抄两份的话，改一边忘一边是迟早的事。"""
    return {
        "ok": True,
        "max_live_per_device": commands.MAX_LIVE_PER_DEVICE,
        "max_capture_duration_ms": commands.MAX_CAPTURE_DURATION_MS,
        "ops": commands.ops_catalog(),
    }


# 注册顺序要紧：字面量路径必须排在 /{request_id} 之前，
# 否则 "claim"、"ops" 会被当成 request_id 匹配掉。
@app.post("/api/v1/commands/claim", dependencies=[Depends(require_ingest_token)])
async def command_claim(request: Request, conn=Depends(get_conn)):
    """设备领取一条待执行指令。

    进出都是纯文本（`mac|boot_id|fw` -> `request_id|op|k=v;k=v|timeout_ms`），
    板端因此不需要 JSON 库。没有活干时返回字面量 "none"（200，不是 404：
    用 404 表达"没有"会逼板端多写一条错误分支）。
    """
    body = (await request.body()).decode("utf-8", "replace")
    mac, boot_id, fw = commands.decode_claim_request(body)
    row = commands.claim(conn, device_mac=mac, boot_id=boot_id, fw_version=fw)
    if row is None:
        return Response(content=commands.CLAIM_NONE, media_type="text/plain")
    return Response(content=commands.encode_claim(row), media_type="text/plain")


@app.post("/api/v1/commands", status_code=201,
          dependencies=[Depends(require_control_token)])
def command_create(payload: CommandCreate, request: Request, conn=Depends(get_conn)):
    row, deduped = commands.create(
        conn,
        device_mac=payload.device_mac,
        op=payload.op,
        params=payload.params,
        client_token=payload.client_token,
        note=payload.note,
        created_by=request.client.host if request.client else None,
    )
    body = commands.to_dict(row, commands.now_ms(),
                            commands.events_of(conn, row["request_id"]))
    # 幂等命中时返回 200 而不是 201：状态码本身就说明"这次点击没有产生新指令"，
    # 前端不必去比对时间戳来猜。
    return JSONResponse(
        status_code=200 if deduped else 201,
        content={"ok": True, "deduped": deduped, "command": body},
        headers={"X-Deduped": "1" if deduped else "0"},
    )


@app.get("/api/v1/commands")
def command_list(
    limit: int = Query(default=50, ge=1, le=500),
    state: str | None = Query(default=None, description="逗号分隔，如 pending,running"),
    device_mac: str | None = None,
    op: str | None = None,
    conn=Depends(get_conn),
):
    return {
        "ok": True,
        "server_time_ms": int(time.time() * 1000),
        "stats": commands.stats(conn),
        "commands": commands.list_commands(
            conn, limit=limit, state=state, device_mac=device_mac, op=op
        ),
    }


@app.get("/api/v1/commands/{request_id}")
def command_get(request_id: str, with_events: bool = True, conn=Depends(get_conn)):
    return {
        "ok": True,
        "server_time_ms": int(time.time() * 1000),
        "command": commands.get_command(conn, request_id, with_events=with_events),
    }


@app.post("/api/v1/commands/{request_id}/cancel",
          dependencies=[Depends(require_control_token)])
def command_cancel(request_id: str, conn=Depends(get_conn)):
    row = commands.cancel(conn, request_id)
    return {"ok": True, "command": commands.to_dict(row, commands.now_ms())}


@app.post("/api/v1/commands/{request_id}/result",
          dependencies=[Depends(require_ingest_token)])
def command_result(request_id: str, payload: CommandResultIn, conn=Depends(get_conn)):
    row = commands.apply_result(
        conn,
        request_id,
        state=payload.state,
        boot_id=payload.boot_id,
        device_mac=payload.device_mac,
        progress=payload.progress,
        error_code=payload.error_code,
        error_message=payload.error_message,
        result=payload.result,
        samples_batch_id=payload.samples_batch_id,
        n_samples=payload.n_samples,
        t_device_ms=payload.t_device_ms,
    )
    return {
        "ok": True,
        "command": commands.to_dict(row, commands.now_ms(),
                                    commands.events_of(conn, request_id)),
    }


# ============================================================ 第3周：按键闭环
#
# 场景：佩戴者按下板上按键 -> 板端立刻给本地物理反馈（不等网络）-> 事件上报
# 到这里 -> Web 实时看到 -> Web 点"回应/取消" -> 走第2周的指令通道下发 notify
# -> 设备领取并播放对应反馈。
#
# 鉴权口径与前两周一致：
#   板端上报按键 -> INGEST_TOKEN（和 ingest/claim/result 同一把，板子上只配一把）
#   Web 回应/取消 -> CONTROL_TOKEN（"能改设备行为"的操作，和下发指令同级）
#   读事件列表     -> 不设鉴权，口径同 /api/v1/readings（只读、不含密钥）


class ButtonPress(BaseModel):
    device_mac: str
    boot_id: str
    # press_seq 在"本次启动"内自增；幂等键 (mac, boot_id, press_seq) 保证
    # 板端重试不会把一次按键变成两次。
    press_seq: int = Field(ge=0)
    fw_version: str | None = Field(default=None, max_length=32)
    t_press_uptime_ms: int | None = Field(default=None, ge=0)
    t_device_ntp_ms: int | None = None
    ntp_synced: bool = False
    ntp_sync_age_s: int | None = Field(default=None, ge=0)
    queue_dropped: int = Field(default=0, ge=0)


@app.post("/api/v1/button", dependencies=[Depends(require_ingest_token)])
def button_press(payload: ButtonPress, conn=Depends(get_conn)):
    """板端上报一次按键。新事件 201；幂等命中（重试重发）200 + X-Deduped:1。

    状态码本身就说明"这次上传是不是第一次"，板端与排查的人都不必比对时间戳。
    """
    row, deduped = buttons.record_press(
        conn,
        device_mac=payload.device_mac,
        boot_id=payload.boot_id,
        press_seq=payload.press_seq,
        fw_version=payload.fw_version,
        t_press_uptime_ms=payload.t_press_uptime_ms,
        t_device_ntp_ms=payload.t_device_ntp_ms,
        ntp_synced=payload.ntp_synced,
        ntp_sync_age_s=payload.ntp_sync_age_s,
        queue_dropped=payload.queue_dropped,
    )
    body = buttons.to_dict(row, buttons.now_ms(),
                           buttons.command_of(conn, row["request_id"]))
    return JSONResponse(
        status_code=200 if deduped else 201,
        content={"ok": True, "deduped": deduped, "event": body},
        headers={"X-Deduped": "1" if deduped else "0"},
    )


@app.get("/api/v1/button/events")
def button_events(
    limit: int = Query(default=30, ge=1, le=200),
    device_mac: str | None = None,
    state: str | None = Query(default=None, description="逗号分隔：received,acked,cancelled"),
    conn=Depends(get_conn),
):
    """Web 端轮询用。顺带惰性结算指令超时（和 /api/v1/status 同一个机制），
    于是"notify 指令是否还活着"在这里看到的与指令面板永远一致。"""
    return {
        "ok": True,
        "server_time_ms": int(time.time() * 1000),
        "stats": buttons.stats(conn),
        "events": buttons.list_events(conn, limit=limit, device_mac=device_mac,
                                      state=state),
    }


class ButtonRespond(BaseModel):
    decision: str = Field(description="ack=回应, cancel=取消")
    client_token: str | None = Field(default=None, max_length=64)


@app.post("/api/v1/button/events/{event_id}/respond",
          dependencies=[Depends(require_control_token)])
def button_respond(event_id: int, payload: ButtonRespond, request: Request,
                   conn=Depends(get_conn)):
    """Web 对一次按键作出回应/取消。

    内部通过 buttons.respond() -> commands.create(op="notify") 生成指令，
    复用第2周整套领取/状态机/超时/审计；返回体里带上这条指令，
    前端可以直接把它的 request_id 和状态显示在事件行上。
    """
    row, cmd, deduped = buttons.respond(
        conn, event_id,
        decision=payload.decision,
        client_token=payload.client_token,
        actor=request.client.host if request.client else "web",
    )
    body = buttons.to_dict(row, buttons.now_ms(),
                           buttons.command_of(conn, cmd["request_id"]))
    return JSONResponse(
        status_code=200 if deduped else 201,
        content={"ok": True, "deduped": deduped, "event": body,
                 "command": commands.to_dict(cmd, commands.now_ms())},
        headers={"X-Deduped": "1" if deduped else "0"},
    )


# ============================================================ 第4周：自然语言助手
#
# 一句话 -> 受控意图（query_history / request_capture / clarify / reject）
# -> 调用已有的 /api/v1/readings 或 /api/v1/commands(op=capture) -> 结构化结果。
#
# 鉴权口径：助手会下发写指令，因此比只读接口更接近 /api/v1/commands，
# 沿用同一把 CONTROL_TOKEN。没有配置 token 的本地开发保持零配置可用。
# LLM 是否启用只影响"这句话怎么翻译"，不影响"谁能调"。两者不能混为一谈。


class AssistantAsk(BaseModel):
    text: str = Field(min_length=0, max_length=500)
    device_mac: str | None = Field(default=None, max_length=64)
    # engine: auto=有 key 用模型、无 key/出错则用规则；rules 强制离线规则；
    # llm 只试模型（失败仍降级，不会把功能打挂）。
    engine: str = Field(default="auto")
    wait_ms: int | None = Field(default=None, ge=0, le=120_000)
    client_token: str | None = Field(default=None, max_length=64)


@app.get("/api/v1/assistant/info")
def assistant_info(conn=Depends(get_conn)):
    """助手能力自述：前端用它渲染示例问题，也让人一眼看到当前用哪个引擎、
    白名单里有哪些设备。模型是否启用是"配置事实"，不是秘密。"""
    cfg = assistant.llm_config()
    return {
        "ok": True,
        "version": assistant.VERSION,
        "actions": [
            {"intent": assistant.QUERY_HISTORY, "label": "查看历史数据",
             "write": False, "endpoint": "/api/v1/readings"},
            {"intent": assistant.REQUEST_CAPTURE, "label": "请求一次新采集",
             "write": True, "endpoint": "/api/v1/commands", "op": "capture"},
        ],
        "llm": {
            "enabled": assistant.llm_available(),
            "configured": bool(cfg["api_key"]),
            "disabled_by_env": not cfg["enabled"],
            "model": cfg["model"],
            "base_url": cfg["base_url"],
            "note": "未配置 OPENAI_API_KEY 时自动使用规则引擎，功能不失效",
        },
        "error_codes": [
            {"code": code, "level": level, "message": msg}
            for code, (level, msg) in assistant.ERROR_CATALOG.items()
        ],
        "allowed_devices": assistant.allowed_devices(conn),
        "allowlist_source": ("DEVICE_ALLOWLIST"
                             if (os.environ.get("DEVICE_ALLOWLIST") or "").strip()
                             else "batches(服务端见过的设备)"),
    }


@app.post("/api/v1/assistant/ask",
          dependencies=[Depends(require_control_token)])
def assistant_ask(payload: AssistantAsk, request: Request, conn=Depends(get_conn)):
    """自然语言入口。**永远返回 200 + 统一信封**：
    越界、含糊、无数据、设备不回都是结构化的 ok=false，而不是 HTTP 错误。

    这里刻意不抛 4xx/5xx：助手是"翻译+编排"层，用户说的是一句人话，
    它不该用协议级错误回应。前端只需判断 body.ok 和 body.error.code，
    错误分类全部走稳定错误码，不解析中文。
    """
    engine = (payload.engine or "auto").strip().lower()
    if engine not in ("auto", "rules", "llm"):
        engine = "auto"
    result = assistant.ask(
        conn, payload.text, device_mac=payload.device_mac, engine=engine,
        wait_ms=payload.wait_ms, client_token=payload.client_token,
        created_by=request.client.host if request.client else None,
    )
    result["request"] = {"text": payload.text, "engine": engine,
                         "device_mac": payload.device_mac,
                         "wait_ms": payload.wait_ms}
    return result


# 界面挂在最后：Starlette 按注册顺序匹配，先注册的 /api 与 /health 不会被它抢走。
# ============================================================ 第5周：摄像头抓拍
#
# 场景：佩戴者按下 BOOT 键（或 Web 下发 capture 指令）-> 板端抓一张 JPEG ->
# 元信息走 query、画面走 body 裸字节 POST 上来 -> 入库落盘 -> Web 轮询列表显示。
#
# 为什么不用 multipart / base64：
#   - multipart 要在板端拼 boundary，Arduino 上徒增代码与出错面；
#   - base64 白送 33% 的体积，还要多做一次编解码。
#   元信息放 query、画面放 body，是这条路里最省事、也最容易用 curl 复现的形态。
#   JPEG 里必然含 0x00 与 0xFF，板端必须按字节长度发，不能当 C 字符串——
#   这是第5周在固件侧踩过、并在 uplink_post_bytes 里解决的坑。
#
# 鉴权口径与前几周一致：
#   板端上传照片 -> INGEST_TOKEN（和 ingest/claim/result/button 同一把）
#   读照片       -> 不设鉴权，口径同 /api/v1/readings（只读、不含密钥）


def _opt_int(value):
    """query 里的可空整数。

    板端没同步过 NTP 时会显式写 null，而字符串 "null" 对 FastAPI 的类型解析
    是非法值、会 422——设备没错，是我这边没接住。这里统一把 null/空串收成 None。
    """
    if value is None:
        return None
    text = str(value).strip()
    if text == "" or text.lower() in ("null", "none"):
        return None
    try:
        return int(text)
    except ValueError:
        raise HTTPException(status_code=400, detail={
            "code": "bad_param",
            "message": "期望整数或 null，收到 %r" % value})


@app.post("/api/v1/images", dependencies=[Depends(require_ingest_token)])
async def image_upload(
    request: Request,
    conn=Depends(get_conn),
    device_mac: str = Query(..., description="设备 MAC，AA:BB:CC:DD:EE:FF"),
    boot_id: str = Query(..., description="本次启动标识，幂等键的一半"),
    image_seq: int = Query(..., ge=0, description="本次启动内第几张，幂等键的另一半"),
    fw_version: str | None = Query(default=None),
    t_device_ms: str | None = Query(default=None, description="抓图时刻（板上单调时钟）"),
    press_seq: str | None = Query(default=None, description="触发它的按键序号"),
    request_id: str | None = Query(default=None, description="非空=由某条指令触发"),
    ntp_synced: bool = Query(default=False),
    ntp_sync_age_s: str | None = Query(default=None),
    t_device_ntp_ms: str | None = Query(default=None),
):
    """板端上传一张 JPEG。新照片 201；幂等命中（重传）200 + X-Deduped:1。

    状态码本身就说明"这张是不是第一次到"，板端与排查的人都不必自己去比时间戳。
    """
    data = await request.body()
    if len(data) > IMAGE_JPEG_MAX_BYTES:
        raise HTTPException(status_code=413, detail={
            "code": "image_too_large",
            "message": "照片 %d 字节，超过上限 %d" % (len(data), IMAGE_JPEG_MAX_BYTES)})
    # request_id 的校验口径和 /api/v1/ingest 完全一致：挂在一个不存在的指令上，
    # 比不挂更糟——那会让"这张图属于哪次远程采集"变成一句谎话。
    rid = (request_id or "").strip() or None
    if rid is not None:
        if not commands.REQUEST_ID_RE.match(rid):
            raise HTTPException(status_code=400, detail={
                "code": "bad_request_id", "message": "request_id 格式非法：%r" % rid})
        if commands.get_row(conn, rid) is None:
            raise HTTPException(status_code=400, detail={
                "code": "unknown_request_id", "message": "request_id 不存在：%s" % rid})
    row, deduped = images.store(
        conn, data=data, image_dir=IMAGE_DIR,
        device_mac=device_mac, boot_id=boot_id, image_seq=image_seq,
        fw_version=fw_version, t_device_ms=_opt_int(t_device_ms),
        press_seq=_opt_int(press_seq), request_id=rid,
        ntp_synced=ntp_synced, ntp_sync_age_s=_opt_int(ntp_sync_age_s),
        t_device_ntp_ms=_opt_int(t_device_ntp_ms),
        source_ip=request.client.host if request.client else None,
    )
    return JSONResponse(
        status_code=200 if deduped else 201,
        content={
            "ok": True, "deduped": deduped,
            # 板端从应答里解析 image_id 做交叉引用，字段名必须与固件约定一致。
            "image_id": row["id"], "n_bytes": row["n_bytes"],
            "sha256": row["sha256"],
            "image": images.to_dict(row),
        },
        headers={"X-Deduped": "1" if deduped else "0"},
    )


@app.get("/api/v1/images")
def image_list(
    limit: int = Query(default=24, ge=1, le=200),
    device_mac: str | None = None,
    request_id: str | None = Query(default=None, description="只看某条指令抓的图"),
    conn=Depends(get_conn),
):
    """Web 端轮询用：最新在前。顺带把总量与最近一张的年龄一起给出，
    否则界面只能显示"有一些照片"，说不清"多久没来新照片了"。"""
    return {
        "ok": True,
        "server_time_ms": int(time.time() * 1000),
        "stats": images.stats(conn),
        "images": images.list_images(
            conn, limit=limit,
            device_mac=device_mac.strip().upper() if device_mac else None,
            request_id=request_id,
        ),
    }


@app.get("/api/v1/images/{image_id}")
def image_get(image_id: int, conn=Depends(get_conn)):
    """按 id 取原始 JPEG 字节。库里只存文件名，字节在磁盘上按需读。"""
    row = images.get(conn, image_id)
    if row is None:
        raise HTTPException(status_code=404, detail={
            "code": "not_found", "message": "照片不存在：id=%d" % image_id})
    path = IMAGE_DIR / row["path"]
    if not path.exists():
        # 元信息在、字节丢了——这是真实故障，必须报出来，不能拿 404 糊过去：
        # 前者说明"曾经收到过、现在磁盘出了问题"，后者说明"从没收到过"。
        raise HTTPException(status_code=410, detail={
            "code": "image_bytes_missing",
            "message": "照片元信息在库里，但磁盘文件已丢失：%s" % row["path"]})
    return Response(
        content=path.read_bytes(), media_type="image/jpeg",
        # 内容寻址 + 不可变：一张照片的字节永不改变，让浏览器放心长期缓存。
        headers={"Cache-Control": "public, max-age=31536000, immutable",
                 "X-Image-Id": str(row["id"])},
    )


# ============================================================ 第5周：语音链路
#
# 链路：板上/电脑录一段 WAV -> 上传（query 元信息 + body 裸字节，口径同照片）
#       -> 服务端识别成文本 -> 原样喂给第4周 assistant.ask() -> 回答合成为语音。
#
# 板子没有喇叭：语音"播报"的落点由 playback_location 决定，默认 pc_browser
# （落在操作电脑浏览器）。board_speaker 是同一套接口给"外接 I2S 功放"预留的。
# 无论落在哪，都必须拿到播放回执（浏览器 onended / 板上播完）才算"已播报"——
# 没有回执就不改 playback_verified，界面如实显示，绝不把"发出音频"当成"播出去了"。
#
# 鉴权口径：
#   上传录音       -> INGEST_TOKEN（和 ingest/claim/result/button/images 同一把）
#   识别/合成/往返 -> CONTROL_TOKEN，**或**设备的 INGEST_TOKEN（见 require_ask_token）
#   读录音/TTS/日志 -> 不设鉴权（只读、不含密钥）


def require_ask_token(request: Request):
    """一次语音问答可能按内容触发写指令（"重新采集一次"），级别同 /assistant/ask。

    但发起者有两种，凭据按角色区分：
      - 操作者（网页）：X-Control-Token，能改设备行为，与下发指令同级；
      - 设备（板子）：X-Ingest-Token。板子上只配了入库这一把令牌——不在板子上
        再放第二把凭据（见 firmware/src/uplink.cpp：多一把就多一种配错的可能，
        而配错的后果是"语音入口永远用不了"）。放行它不会放大权限：设备问的是
        "自己刚录的那段音频"，且意图仍要过设备白名单那道闸门。

    两把都没配置 = 本地零配置，放行（与 require_control_token 同口径）。
    """
    if not CONTROL_TOKEN and not INGEST_TOKEN:
        return
    ctl = request.headers.get("x-control-token") or ""
    ing = request.headers.get("x-ingest-token") or ""
    ok = bool(CONTROL_TOKEN and secrets.compare_digest(ctl, CONTROL_TOKEN)) or \
         bool(INGEST_TOKEN and secrets.compare_digest(ing, INGEST_TOKEN))
    if not ok:
        raise HTTPException(status_code=401,
                            detail="X-Control-Token 或 X-Ingest-Token 缺失或不正确")


class AsrIn(BaseModel):
    audio_id: int = Field(ge=1)
    engine: str = Field(default="auto")
    # 离线/自动化测试用：engine=stub（或 auto 且服务不可用）时把这段文本当成识别结果。
    stub_text: str | None = Field(default=None, max_length=500)
    stub_confidence: float | None = None


class TtsIn(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    engine: str = Field(default="auto")


class VoiceAskIn(BaseModel):
    audio_id: int = Field(ge=1)
    engine: str = Field(default="auto")            # ASR：auto | service | stub
    tts_engine: str | None = Field(default=None)   # TTS：auto | service | stub（None=自动）
    intent_engine: str = Field(default="auto")     # 第4周意图引擎：auto | rules | llm
    wait_ms: int | None = Field(default=None, ge=0, le=120_000)
    client_token: str | None = Field(default=None, max_length=64)
    # 播报落点：pc_browser（默认，电脑浏览器）/ board_speaker（外接喇叭）。
    playback_location: str = Field(default="pc_browser", max_length=32)
    stub_text: str | None = Field(default=None, max_length=500)
    stub_confidence: float | None = None
    # 应答格式：json（默认，给网页）| board（纯文本 key=value，给不引 JSON 库的板子）。
    format: str = Field(default="json", max_length=16)


class PlaybackIn(BaseModel):
    # verified=True 才会把 playback_verified 置 1，且必须真的到过播放结束的回执。
    verified: bool = False
    location: str | None = Field(default=None, max_length=32)


def _pick_voice_engine(payload_engine, allowed, default="auto"):
    """把请求里的引擎名规整到白名单内，非法值退回默认（不 4xx，和 /assistant/ask 同口径）。"""
    e = (payload_engine or "").strip().lower()
    return e if e in allowed else default


@app.post("/api/v1/audio", dependencies=[Depends(require_ingest_token)])
async def audio_upload(
    request: Request,
    conn=Depends(get_conn),
    device_mac: str = Query(..., description="设备 MAC，AA:BB:CC:DD:EE:FF"),
    boot_id: str = Query(..., description="本次启动标识，幂等键的一半"),
    audio_seq: int = Query(..., ge=0, description="本次启动内第几段录音，幂等键的另一半"),
    fw_version: str | None = Query(default=None),
    t_device_ms: str | None = Query(default=None, description="录音开始时刻（板上单调时钟）"),
    hold_ms: str | None = Query(default=None, description="按住说话的时长"),
    press_seq: str | None = Query(default=None, description="触发它的按键序号"),
    source: str | None = Query(default=None, description="board_mic | pc_mic"),
    sample_rate: int = Query(default=voice.DEFAULT_SAMPLE_RATE),
    channels: int = Query(default=1),
    bits_per_sample: int = Query(default=16),
    request_id: str | None = Query(default=None, description="非空=由某条指令触发"),
    ntp_synced: bool = Query(default=False),
    ntp_sync_age_s: str | None = Query(default=None),
    t_device_ntp_ms: str | None = Query(default=None),
):
    """板端上传一段 WAV（body 裸字节）。新录音 201；幂等命中（重传）200 + X-Deduped:1。"""
    data = await request.body()
    if len(data) > AUDIO_MAX_BYTES:
        raise HTTPException(status_code=413, detail={
            "code": "audio_too_large",
            "message": "音频 %d 字节，超过上限 %d" % (len(data), AUDIO_MAX_BYTES)})
    # request_id 校验口径与 ingest/images 完全一致：挂在一个不存在的指令上，
    # 比不挂更糟——那会让"这段录音属于哪次远程采集"变成一句谎话。
    rid = (request_id or "").strip() or None
    if rid is not None:
        if not commands.REQUEST_ID_RE.match(rid):
            raise HTTPException(status_code=400, detail={
                "code": "bad_request_id", "message": "request_id 格式非法：%r" % rid})
        if commands.get_row(conn, rid) is None:
            raise HTTPException(status_code=400, detail={
                "code": "unknown_request_id", "message": "request_id 不存在：%s" % rid})
    # 非 WAV / 空字节由 voice.store_audio 抛 commands.CommandError，
    # 走上面注册的 command_error_handler 统一成 400 结构化错误。
    row, deduped = voice.store_audio(
        conn, data=data, audio_dir=AUDIO_DIR,
        device_mac=device_mac, boot_id=boot_id, audio_seq=audio_seq,
        fw_version=fw_version, t_device_ms=_opt_int(t_device_ms),
        hold_ms=_opt_int(hold_ms), press_seq=_opt_int(press_seq), source=source,
        sample_rate=sample_rate, channels=channels, bits_per_sample=bits_per_sample,
        request_id=rid, ntp_synced=ntp_synced, ntp_sync_age_s=_opt_int(ntp_sync_age_s),
        t_device_ntp_ms=_opt_int(t_device_ntp_ms),
        source_ip=request.client.host if request.client else None,
    )
    return JSONResponse(
        status_code=200 if deduped else 201,
        content={
            "ok": True, "deduped": deduped,
            # 板端从应答里解析 audio_id 做交叉引用，字段名必须与固件约定一致。
            "audio_id": row["id"], "n_bytes": row["n_bytes"],
            "sha256": row["sha256"], "audio_ms": row["audio_ms"],
            "audio": voice.audio_to_dict(row),
        },
        headers={"X-Deduped": "1" if deduped else "0"},
    )


@app.get("/api/v1/audio")
def audio_list(
    limit: int = Query(default=24, ge=1, le=200),
    device_mac: str | None = None,
    conn=Depends(get_conn),
):
    """网页轮询用：最新在前。顺带把总量与最近一段的年龄一起给出。"""
    return {
        "ok": True,
        "server_time_ms": int(time.time() * 1000),
        "stats": voice.audio_stats(conn),
        "audios": voice.list_audio(
            conn, limit=limit,
            device_mac=device_mac.strip().upper() if device_mac else None),
    }


@app.get("/api/v1/audio/{audio_id}")
def audio_get(audio_id: int, conn=Depends(get_conn)):
    """按 id 取原始 WAV 字节。库里只存文件名，字节在磁盘上按需读。"""
    row = voice.get_audio(conn, audio_id)
    if row is None:
        raise HTTPException(status_code=404, detail={
            "code": "audio_not_found", "message": "录音不存在：id=%d" % audio_id})
    path = AUDIO_DIR / row["path"]
    if not path.exists():
        # 元信息在、字节丢了——真实故障，报 410，不能拿 404 糊过去。
        raise HTTPException(status_code=410, detail={
            "code": "audio_bytes_missing",
            "message": "录音元信息在库里，但磁盘文件已丢失：%s" % row["path"]})
    return Response(
        content=path.read_bytes(), media_type="audio/wav",
        headers={"X-Audio-Id": str(row["id"])},
    )


@app.post("/api/v1/asr", dependencies=[Depends(require_control_token)])
def asr_only(payload: AsrIn, conn=Depends(get_conn)):
    """只做"音频 -> 文本"，不触发任何任务。前端拿它显示"识别中间结果"。"""
    row = voice.get_audio(conn, payload.audio_id)
    if row is None:
        raise HTTPException(status_code=404, detail={
            "code": "audio_not_found", "message": "录音不存在：id=%d" % payload.audio_id})
    engine = _pick_voice_engine(payload.engine, ("auto", "service", "stub"))
    try:
        asr = voice.transcribe(voice.row_bytes(row, AUDIO_DIR), engine=engine,
                               stub_text=payload.stub_text,
                               stub_confidence=payload.stub_confidence,
                               sample_rate=row["sample_rate"])
    except voice.VoiceError as exc:
        return JSONResponse(status_code=exc.http_status,
                            content={"ok": False, "error": exc.to_error()})
    return {"ok": True, "audio_id": row["id"], "asr": asr}


@app.post("/api/v1/tts", dependencies=[Depends(require_control_token)])
def tts_only(payload: TtsIn):
    """只做"文本 -> 语音"，返回音频字节。前端拿它试听 / 独立验证合成通道。"""
    engine = _pick_voice_engine(payload.engine, ("auto", "service", "stub"))
    try:
        syn = voice.synthesize(payload.text, engine=engine)
    except voice.VoiceError as exc:
        return JSONResponse(status_code=exc.http_status,
                            content={"ok": False, "error": exc.to_error()})
    return Response(
        content=syn["data"], media_type=syn["mime"],
        headers={"X-Tts-Engine": syn["engine"], "X-Tts-Ms": str(syn["ms"])},
    )


@app.post("/api/v1/voice/ask", dependencies=[Depends(require_ask_token)])
def voice_ask_route(payload: VoiceAskIn, request: Request, conn=Depends(get_conn)):
    """语音总入口：**永远返回 200 + 统一信封**，口径同 /assistant/ask。

    录音->识别->任务->合成，任何一步失败都是结构化的 ok=false + error.code，
    不抛 4xx/5xx：用户说的是一句人话，不该用协议级错误回应它。
    """
    asr_engine = _pick_voice_engine(payload.engine, ("auto", "service", "stub"))
    tts_engine = None if payload.tts_engine is None else _pick_voice_engine(
        payload.tts_engine, ("auto", "service", "stub"))
    intent_engine = _pick_voice_engine(payload.intent_engine, ("auto", "rules", "llm"))
    location = (payload.playback_location or "pc_browser").strip() or "pc_browser"
    result = voice.voice_ask(
        conn, audio_id=payload.audio_id, audio_dir=AUDIO_DIR,
        engine=asr_engine, tts_engine=tts_engine, intent_engine=intent_engine,
        stub_text=payload.stub_text, stub_confidence=payload.stub_confidence,
        wait_ms=payload.wait_ms, client_token=payload.client_token,
        playback_location=location,
        created_by=request.client.host if request.client else None,
    )
    result["request"] = {
        "audio_id": payload.audio_id, "engine": asr_engine,
        "tts_engine": tts_engine, "intent_engine": intent_engine,
        "playback_location": location,
    }
    # 板端口径（format=board）：把同一封信封压成若干行 key=value，
    # 板子不需要 JSON 库就能显示状态与结果——这与 /api/v1/commands/claim
    # 的纯文本应答是同一条路线，不是新发明。网页仍走默认的 json。
    if (payload.format or "json").strip().lower() == "board":
        return Response(content=voice.board_text(result),
                        media_type="text/plain; charset=utf-8")
    return result


@app.post("/api/v1/voice/{voice_id}/board",
          dependencies=[Depends(require_ask_token)])
def voice_board_route(voice_id: int, conn=Depends(get_conn)):
    """板子回来取"我那次问答的最终答复"（纯文本 key=value，口径同 format=board）。

    幂等：指令还没到终态就返回 pending=1 + state=RUNNING，板子继续等、继续轮询；
    到终态则把最终答复写回同一条语音记录（含补上的 TTS），并如实返回。
    """
    text = voice.resolve_board(conn, voice_id, AUDIO_DIR)
    if text is None:
        raise HTTPException(status_code=404, detail={
            "code": "voice_not_found", "message": "语音记录不存在：id=%d" % voice_id})
    return Response(content=text, media_type="text/plain; charset=utf-8")


@app.get("/api/v1/voice/info")
def voice_info():
    """语音能力自述：前端据此决定"播放落点选哪"、当前是否配了 ASR/TTS。
    板子有没有喇叭是"配置事实"，写明了比藏着好。"""
    return voice.info()


@app.get("/api/v1/voice/log")
def voice_log(
    limit: int = Query(default=30, ge=1, le=200),
    device_mac: str | None = None,
    conn=Depends(get_conn),
):
    """语音往返日志：来源、识别、意图、合成、播放落点与是否已播报，逐条可追溯。"""
    return {
        "ok": True,
        "server_time_ms": int(time.time() * 1000),
        "stats": voice.voice_stats(conn),
        "voices": voice.list_voices(
            conn, limit=limit,
            device_mac=device_mac.strip().upper() if device_mac else None),
    }


@app.get("/api/v1/voice/{voice_id}/tts")
def voice_tts(voice_id: int, conn=Depends(get_conn)):
    """按 voice_id 取这次回答合成出的语音字节（前端 <audio> 的 src）。"""
    row = voice.get_voice(conn, voice_id)
    if row is None:
        raise HTTPException(status_code=404, detail={
            "code": "voice_not_found", "message": "语音记录不存在：id=%d" % voice_id})
    if not row["tts_path"]:
        raise HTTPException(status_code=404, detail={
            "code": "tts_missing", "message": "这次往返没有合成语音（合成失败或未合成）"})
    path = AUDIO_DIR / row["tts_path"]
    if not path.exists():
        raise HTTPException(status_code=410, detail={
            "code": "tts_bytes_missing",
            "message": "TTS 元信息在库里，但磁盘文件已丢失：%s" % row["tts_path"]})
    return Response(
        content=path.read_bytes(), media_type=row["tts_mime"] or "audio/wav",
        headers={"X-Voice-Id": str(voice_id)})


@app.post("/api/v1/voice/{voice_id}/playback",
          dependencies=[Depends(require_control_token)])
def voice_playback(voice_id: int, payload: PlaybackIn, conn=Depends(get_conn)):
    """记录播放回执。只有真的收到"播完了"回调才置 verified=1。

    没有回执时这条记录停在 playback_verified=0 —— 这正是我们要的失败方式：
    界面显示"已合成、未确认播报"，而不是假装播过了。
    """
    row = voice.record_playback(conn, voice_id, verified=payload.verified,
                                location=payload.location)
    if row is None:
        raise HTTPException(status_code=404, detail={
            "code": "voice_not_found", "message": "语音记录不存在：id=%d" % voice_id})
    return {"ok": True, "voice": voice.voice_to_dict(row)}


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
