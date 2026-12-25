"""第4周：自然语言入口 —— 「查看已有数据」与「请求重新采集」的分类与诚实回答。
（第7周起新增第 4 类动作：按需环境图像 "image"——"拍照/看看环境" 走 image 指令。）

两条铁律（对着课程第 4 周的验收点）：
  1. 查询与请求采集必须分离：查询只读记录、绝不改设备行为；请求采集必须走
     指令通道（commands.create，op=capture）。一个句子要么是 query 要么是 collect，
     不存在"顺便看一下再采一次"这种混答。
  2. 诚实性：无设备完成证据不得回复"已采集成功"。回答只能由真实结果驱动：
       指令刚下发      -> 只能答"已受理/等待设备执行"（附 request_id）；
       设备执行完成且服务端实收样本 -> 才能报"采集完成，服务端实收 N 条"；
       失败/超时/无人领取 -> 如实报对应状态；
       查询旧数据时如果最后一批已经很旧，必须说明时间与"不能当作当前状态"。

语言模型只在"结构化、可校验"的前提下参与：
  - 模型必须吐 {"action": "query"|"collect", "device_mac": ..., "n": ..., "interval_ms": ...}
    这样的 JSON；解析失败 / 超时 / 无密钥一律降级到确定性关键字规则——
    任何情况下都必须给出答复，不允许整个功能失效。
  - 关键字规则同时是安全护栏：句子只要明确包含"查看 / 重新采集"这类词，
    就以关键字判定为准，不采信模型的相反判断（"查看上次数据"绝不能触发采集）。
  - 运行时语言模型只从环境变量读密钥（LLM_BASE_URL / LLM_API_KEY / LLM_MODEL），
    与开发助手分开配置，密钥不入库、不进前端。

设备范围：目标 MAC 必须是本系统见过的设备（batches 表里去重），
或环境变量 DEVICE_MAC_WHITELIST（逗号分隔）内的设备；参数校验复用
commands.validate_params 的唯一一份范围，前端不另抄。
"""

import json
import os
import re
import secrets
import time
from datetime import datetime

import httpx

import commands
import context
import db
import remind
import snapshots
import sources
import task_context
import vision

# 查询结果"新鲜"的门槛：超过这个时间就不再当作当前状态
QUERY_STALE_MS = 60_000

MAC_RE = commands.MAC_RE

# 确定性关键字规则（安全护栏，永不失效）。顺序无所谓，命中即判定。
COLLECT_WORDS = (
    "重新采集", "重新采", "再采集", "再采一次", "采集一次", "采一次",
    "立即采集", "现在采集", "采集", "采样", "采个样", "重新测", "再测一次",
    "测一次", "再测",
)
QUERY_WORDS = (
    "查看", "查询", "看看", "上次数据", "最近数据", "最新数据", "现在数据",
    "历史数据", "数据怎么样", "数据如何", "有没有数据", "上次", "最近", "最新",
    "数据",
)
# 询问某条采集指令的执行结果：只读状态、绝不新发指令
STATUS_WORDS = (
    "采集结果", "完成没有", "完成了吗", "好了吗", "成功了吗", "采完了",
    "有没有采到", "采到没有", "采到了吗", "有结果",
)
# 第10周：多源状态 —— 各源独立状态（未尝试/失败/成功/陈旧）与数据年龄，只读。
# 与 STATUS_WORDS 分开：STATUS 问"最近一条采集指令执行得怎样"，
# 这个问"定位/惯性/网络这些来源现在各是什么情况"。
SOURCE_STATUS_WORDS = (
    "源状态", "各源状态", "传感器状态", "多源状态", "定位状态", "网络状态",
    "数据年龄", "有位置吗", "定位到了吗", "定位到没有", "位置更新了吗",
    "位置没更新", "在线吗", "定位正常吗",
)
# 第11周：解释上下文 —— "已知事实＋待确认信息"（三层：原始观测/派生状态/交互决策）。
# 与 SOURCE_STATUS 不同：那问"各源原始状态"，这个问"综合起来现在什么情况、还要确认什么"。
CONTEXT_WORDS = (
    "现在什么情况", "什么情况", "怎么回事", "解释一下", "设备状态",
    "设备怎么样", "现在怎么样", "现在状态", "环境怎么样", "说说现在",
    "有什么需要确认", "要确认什么", "现在在哪里", "设备在哪", "怎么了",
)
# 第6周：用户反悔 / 想停 —— 取消当前任务（含未领取的采集指令）、停止播报、回空闲。
# "停止采集" 在这里也归取消类：用户主观上是不想要这次采集了，交给取消语义处理。
CANCEL_WORDS = (
    "取消", "撤销", "算了", "别采了", "不采了", "不要了", "停下来",
    "停止采集", "停止播报", "别说了", "闭嘴", "停了吧", "别播了", "停",
)
# 第7周：按需环境快照 —— "拍一张环境图 / 看看环境"。全部用多字动作短语，
# 不带裸词（"环境/图像/画面"），避免把"查看环境数据"这类采集/查询句子误判成图像。
IMAGE_WORDS = (
    "拍照", "拍张照", "拍个照", "拍一张", "拍照片", "拍一下",
    "看看环境", "查看环境", "看下环境", "看环境",
    "查看画面", "看看画面", "看下画面",
    "环境图像", "环境的图像", "环境快照",
)
# 第8周：重新采集 —— 对刚才那张画面补拍一张（走同一 image 指令通道）。
# "重拍/再拍一张"比"拍一张"更具体：语义都是取一张新图，但回答要交代"重拍"。
RECAPTURE_WORDS = (
    "重拍", "重新拍", "再拍一张", "重拍一张", "再拍一次", "重新拍一张",
    "拍一张新的", "重新拍一张",
)
# 第8周：识别结果 —— 读最新一次推理（标签/分数/拒识/来源），只读、不新发指令。
IMAGE_RESULT_WORDS = (
    "识别结果", "识别一下", "识别下", "看到了什么", "画面怎么样", "画面如何",
    "这张图", "遮挡吗", "能不能看清", "能看清吗", "画面识别", "是什么场景",
)
# 第9周：对"要重拍吗"的询问回答"忽略/不用"——关闭该询问、进入冷却期。
# 与取消词（"算了/不要了"）刻意分开：取消停的是任务，忽略停的是"别再问了"。
ASK_IGNORE_WORDS = (
    "忽略", "不重拍", "不用重拍", "不需要重拍", "不需要拍了", "别重拍了",
)
# 第12周：提醒偏好 —— 用户对主动提醒的有限反馈（关闭/稍后/恢复默认/查看）。
# 与 ASK_IGNORE 分开：忽略停的是"当前这条询问"，关闭停的是"本轮以后的提醒"。
REMIND_OFF_WORDS = (
    "这次不用提醒", "不用提醒", "别再提醒", "别提醒了", "先别提醒",
    "不用再提醒", "不要再提醒", "不提醒了", "不用问了", "别问了",
)
REMIND_LATER_WORDS = (
    "稍后再说", "过会儿再说", "待会再说", "一会儿再说", "晚点再说",
    "稍后再提醒", "过会儿再提醒",
)
REMIND_RESTORE_WORDS = (
    "恢复默认", "恢复提醒", "继续提醒", "重新提醒", "重新开始提醒",
    "默认提醒", "恢复通知",
)
REMIND_REVIEW_WORDS = (
    "提醒偏好", "提醒设置", "查看提醒", "查看偏好", "提醒状态", "还提醒吗",
)

TRUST_TEXT = {
    "ntp_fresh": "NTP 新鲜", "ntp_stale": "NTP 陈旧",
    "ntp_expired": "NTP 已过期", "unsynced": "未同步",
}


def known_devices(conn):
    """可对之操作的设备集合：白名单优先，否则用系统真正见过的设备。"""
    whitelist = os.environ.get("DEVICE_MAC_WHITELIST", "").strip()
    if whitelist:
        out = []
        for part in whitelist.split(","):
            mac = part.strip().upper()
            if MAC_RE.match(mac):
                out.append(mac)
        return out
    rows = conn.execute(
        "SELECT DISTINCT device_mac FROM batches"
    ).fetchall()
    return sorted({r["device_mac"] for r in rows})


def extract_mac(text):
    m = re.search(r"([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", text or "")
    return m.group(0).upper() if m else None


# ---------------------------------------------------------------- 确定性规则
def _keyword_action(text):
    # 取消优先于一切：用户反悔/喊停时，绝不解释成"再来一次"
    if any(w in text for w in CANCEL_WORDS):
        return "cancel"
    has_collect = any(w in text for w in COLLECT_WORDS)
    has_query = any(w in text for w in QUERY_WORDS)
    has_image = any(w in text for w in IMAGE_WORDS)
    has_recapture = any(w in text for w in RECAPTURE_WORDS)
    if (has_collect and has_query) or (has_collect and has_image) \
            or (has_collect and has_recapture):
        return "mixed"
    if has_recapture:
        # "重拍/再拍一张"比"拍一张"更具体：同一 image 指令通道，但回答交代重拍
        return "recapture"
    if has_image:
        # 图像词优先于通用查询词："看看环境"是拍照，不是"查看数据"。
        # collect 与 image 同可能是"拜托再来一次"语感，交给人澄清。
        return "image"
    if has_collect:
        return "collect"
    if has_query:
        return "query"
    return None


def _keyword_params(text):
    """从"采 100 个 / 间隔 50"这类表述里抠参数；抠不到就留给默认值。"""
    params = {}
    m = re.search(r"(\d+)\s*(?:个|条|样本)", text)
    if m:
        params["n"] = int(m.group(1))
    m = re.search(r"(?:间隔|每)\s*(\d+)\s*(?:ms|毫秒)?", text, re.I)
    if m:
        params["interval_ms"] = int(m.group(1))
    return params


# ---------------------------------------------------------------- 语言模型路径
def _parse_llm_json(content):
    """只接受严格 JSON 的意图对象；任何偏差都返回 None，交给关键字规则兜底。"""
    if not content:
        return None
    m = re.search(r"\{.*\}", content, re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
    except (ValueError, TypeError):
        return None
    if not isinstance(obj, dict):
        return None
    action = obj.get("action")
    if action not in ("query", "collect", "cancel", "image"):
        return None
    out = {"action": action}
    mac = obj.get("device_mac")
    if isinstance(mac, str) and MAC_RE.match(mac.strip().upper()):
        out["device_mac"] = mac.strip().upper()
    for k in ("n", "interval_ms"):
        v = obj.get(k)
        if isinstance(v, int) and not isinstance(v, bool):
            out[k] = v
    return out


def _ask_llm(text):
    base = os.environ.get("LLM_BASE_URL", "").strip().rstrip("/")
    key = os.environ.get("LLM_API_KEY", "").strip()
    model = os.environ.get("LLM_MODEL", "").strip()
    if not (base and key and model):
        return None
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": (
                "你是遥测系统的自然语言入口。把用户的请求分类成四类任务之一，"
                "只输出一个 JSON 对象，不要输出其它文字：\n"
                "1) 查看已有数据：{\"action\":\"query\"}\n"
                "2) 请求设备重新采集：{\"action\":\"collect\","
                "\"device_mac\":\"AA:BB:CC:DD:EE:FF\"或null,"
                "\"n\":\"样本数\"或null,\"interval_ms\":\"间隔毫秒\"或null}\n"
                "3) 取消/停止当前任务：{\"action\":\"cancel\"}\n"
                "4) 请求拍一张环境图像/看看画面：{\"action\":\"image\","
                "\"device_mac\":\"AA:BB:CC:DD:EE:FF\"或null}\n"
                "设备 MAC 只在用户明确给出时填写；n / interval_ms 只在用户明确提出时填写。")},
            {"role": "user", "content": text},
        ],
        "temperature": 0,
        "max_tokens": 120,
    }
    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    try:
        r = httpx.post(base + "/chat/completions", headers=headers,
                       json=payload, timeout=6.0)
    except httpx.HTTPError:
        return None
    if r.status_code != 200:
        return None
    try:
        content = r.json()["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    return _parse_llm_json(content)


# ---------------------------------------------------------------- 意图解析
def parse_intent(text, devices):
    """返回 {action, device_mac, params, reason}。
    action ∈ query / collect / image / recapture / image_result
             / cancel / clarify / refuse / status / source_status / context
             / ask_ignore / remind_off / remind_later / remind_restore
             / remind_review。
    """
    t = (text or "").strip()
    if not t:
        return {"action": "clarify", "device_mac": None, "params": {},
                "reason": "没有收到你的问题，请再说一次。"}

    # 询问已有采集指令的结果：只读状态，永远不新发指令
    if any(w in t for w in STATUS_WORDS):
        return {"action": "status", "device_mac": None, "params": {},
                "reason": "Status query — 只读"}

    # 第10周：多源状态 —— 定位/惯性/网络各源现状，只读，不新发指令
    if any(w in t for w in SOURCE_STATUS_WORDS):
        return {"action": "source_status", "device_mac": None, "params": {},
                "reason": "Multi-source status — 只读（第10周）"}

    # 第11周：解释上下文 —— 已知事实＋待确认信息，只读，不新发指令
    if any(w in t for w in CONTEXT_WORDS):
        return {"action": "context", "device_mac": None, "params": {},
                "reason": "Context explain — 只读（第11周）"}

    # 第8周：识别结果 —— 只读最新推理（标签/分数/拒识/来源），不新发指令
    if any(w in t for w in IMAGE_RESULT_WORDS):
        return {"action": "image_result", "device_mac": None, "params": {},
                "reason": "Inference query — 只读"}

    # 第9周：对"要重拍吗"的回答"忽略/不用"——关询问、进冷却
    if any(w in t for w in ASK_IGNORE_WORDS):
        return {"action": "ask_ignore", "device_mac": None, "params": {},
                "reason": "忽略重拍询问（第9周）"}

    # 第12周：提醒偏好 —— 先于通用关键字（"恢复提醒"不是查询也不是采集）。
    # 查看只读放在最前，避免"提醒设置"被下面的字面意图吞掉。
    if any(w in t for w in REMIND_REVIEW_WORDS):
        return {"action": "remind_review", "device_mac": None, "params": {},
                "reason": "查看提醒偏好（第12周，只读）"}
    if any(w in t for w in REMIND_OFF_WORDS):
        return {"action": "remind_off", "device_mac": None, "params": {},
                "reason": "关闭本轮提醒（第12周）"}
    if any(w in t for w in REMIND_LATER_WORDS):
        return {"action": "remind_later", "device_mac": None, "params": {},
                "reason": "稍后提醒（第12周）"}
    if any(w in t for w in REMIND_RESTORE_WORDS):
        return {"action": "remind_restore", "device_mac": None, "params": {},
                "reason": "恢复默认提醒（第12周）"}

    try:
        llm = _ask_llm(t)
    except Exception:
        llm = None

    kw = _keyword_action(t)
    if kw == "mixed":
        return {"action": "clarify", "device_mac": None, "params": {},
                "reason": "一句话里同时包含互相冲突的动作（查看/重新采集/拍照），"
                          "请分开说：要看数据就说“查看数据”，要重新采就说"
                          "“重新采集”，要看环境就说“看看环境”。"}

    action = kw
    params = _keyword_params(t)
    if llm:
        # 关键字规则是安全护栏：词面明确的句子（查看/重新采集）不采信模型相反判断
        if action is None:
            action = llm["action"]
        for k in ("n", "interval_ms"):
            if k in params:
                continue          # 用户明说了数字，以用户为准
            if k in llm:
                params[k] = llm[k]
        llm_mac = llm.get("device_mac")

    if action is None:
        return {"action": "clarify", "device_mac": None, "params": {},
                "reason": "没听懂要做什么。可以说“查看数据”看最近状态，"
                          "或说“重新采集”让设备再采一次。"}

    if action == "cancel":
        # 取消/停止：不关心设备与参数，取消的是"当前进行中的任务"
        return {"action": "cancel", "device_mac": None, "params": {},
                "reason": "取消当前任务"}

    mac_in = extract_mac(t)
    device = mac_in or (llm_mac if llm else None)
    if device:
        if device not in devices:
            return {"action": "refuse", "device_mac": device, "params": {},
                    "reason": "设备 %s 不在已知设备列表中，无法对它操作。"
                              "本系统见过的设备：%s"
                              % (device, "、".join(devices) if devices else "（还没有）")}
        return {"action": action, "device_mac": device, "params": params,
                "reason": "ok"}

    if action in ("collect", "image", "recapture"):
        # 请求采集 / 拍照 / 重拍都要落到某台设备上（同一设备范围与澄清口径）
        if not devices:
            verb = {"collect": "请求采集", "image": "请求拍照",
                    "recapture": "请求重拍"}[action]
            return {"action": "refuse", "device_mac": None, "params": {},
                    "reason": "本系统还没有见过任何设备上报数据，无法%s。" % verb}
        if len(devices) > 1:
            return {"action": "clarify", "device_mac": None, "params": params,
                    "reason": "检测到多台已知设备：%s；请说明针对哪一台。"
                              % "、".join(sorted(devices))}
        return {"action": action, "device_mac": devices[0], "params": params,
                "reason": "ok"}

    # query：没指定设备也没关系，就答全系统最近的数据
    return {"action": "query", "device_mac": devices[0] if devices else None,
            "params": params, "reason": "ok"}


# ---------------------------------------------------------------- 三种回答
def _fmt_age(ms):
    if ms < 60_000:
        return "%.0f 秒" % (ms / 1000)
    return "%.1f 分钟" % (ms / 60_000)


def _fmt_clock(ms):
    return datetime.fromtimestamp(ms / 1000).strftime("%H:%M:%S")


def query_answer(conn, intent):
    mac = intent.get("device_mac")
    if mac:
        row = conn.execute(
            "SELECT * FROM batches WHERE device_mac=? ORDER BY id DESC LIMIT 1",
            (mac,),
        ).fetchone()
    else:
        row = conn.execute("SELECT * FROM batches ORDER BY id DESC LIMIT 1").fetchone()
    if row is None:
        return "服务端还没有收到任何数据。"

    row = dict(row)
    now = commands.now_ms()
    age_ms = now - row["t_server_recv_ms"]
    trust = db.trust_level(row["ntp_synced"], row["ntp_sync_age_s"])
    parts = (
        "最近数据来自 %s（boot %s）：服务端 %s 接收，批内 %d 条样本，"
        "时间戳可信度 %s。"
        % (row["device_mac"], row["boot_id"], _fmt_clock(row["t_server_recv_ms"]),
           row["n_readings"], TRUST_TEXT.get(trust, trust))
    )
    if age_ms > QUERY_STALE_MS:
        parts += "该数据接收于 %s 前，已不能当作当前状态。" % _fmt_age(age_ms)
    return parts


def collect_answer(conn, text, intent):
    """请求采集：走指令通道下发 capture；回答只看真实状态。"""
    raw_params = intent.get("params") or {}
    try:
        # 先用自己的范围校验把错挡在指令通道前面（给出可读回答）；
        # 注意别把校验后的 params 传回 create——validate_params 会附加派生字段
        # duration_ms，而 create 内部还会校验一遍，传回去会被当未知参数拒绝。
        checked = commands.validate_params("capture", raw_params)
    except commands.CommandError as exc:
        return {"intent": intent, "answer": "参数无法执行：%s" % exc.message,
                "command": None, "error_code": exc.code}
    token = "ast-" + secrets.token_hex(8)
    try:
        row, deduped = commands.create(conn, device_mac=intent["device_mac"],
                                       op="capture", params=raw_params,
                                       client_token=token,
                                       note="assistant: " + text[:120],
                                       created_by="assistant")
    except commands.CommandError as exc:
        return {"intent": intent, "answer": "下发失败：%s" % exc.message,
                "command": None, "error_code": exc.code}

    cmd = commands.to_dict(row, now=commands.now_ms(),
                           events=commands.events_of(conn, row["request_id"]))
    rid = cmd["request_id"]
    if deduped:
        answer = "该请求刚刚提交过，未重复下发：仍是指令 %s（%s）。" % (
            rid, cmd["state_text"])
    else:
        n, iv = checked["n"], checked["interval_ms"]
        answer = (
            "已受理：采集指令 %s 已下发（%d 条 × %d ms，设备最迟约 %d 秒领取）。"
            "执行结果会以界面上该指令的真实状态为准，请稍候。"
            % (rid, n, iv, cmd["ttl_ms"] // 1000)
        )
    return {"intent": intent, "answer": answer, "command": cmd, "error_code": None}


# 失败/不可用原因的人话映射（第7周：镜头遮挡 / 画面不可用要能读得懂）
IMAGE_FAIL_TEXT = {
    "occluded": "镜头遮挡或画面不可用",
    "frame_unavailable": "画面不可用（无有效视频帧）",
    "camera_error": "摄像头采集错误",
}


def image_answer(conn, text, intent):
    """请求拍一张环境图：走指令通道下发 image；回答只看真实状态。

    与 collect_answer 同一套口径：下发成功只答"已受理 + request_id"，
    绝不在拿到图像回执前声称拍到了。
    """
    token = "ast-" + secrets.token_hex(8)
    try:
        row, deduped = commands.create(conn, device_mac=intent["device_mac"],
                                       op="image", params={},
                                       client_token=token,
                                       note="assistant: " + text[:120],
                                       created_by="assistant")
    except commands.CommandError as exc:
        return {"intent": intent, "answer": "下发失败：%s" % exc.message,
                "command": None, "error_code": exc.code}

    cmd = commands.to_dict(row, now=commands.now_ms(),
                           events=commands.events_of(conn, row["request_id"]))
    rid = cmd["request_id"]
    if deduped:
        answer = "该请求刚刚提交过，未重复下发：仍是指令 %s（%s）。" % (
            rid, cmd["state_text"])
    else:
        answer = (
            "已受理：图像指令 %s 已下发（设备最迟约 %d 秒领取）。"
            "拿到画面会连同采集时刻一起显示，稍候。"
            % (rid, cmd["ttl_ms"] // 1000)
        )
    return {"intent": intent, "answer": answer, "command": cmd, "error_code": None}


def image_result_answer(conn):
    """第8周：回答"看到了什么 + 还有什么不能确定"（只读，不新发指令）。

    读的是"图像 → 推理结果"里的最新一条；答句由 vision.human_line 输出，
    其中固定的两句话就是本周验收口径：来源标注（回放不冒充实拍）、
    "分数未校准，不代表现实正确率"。
    """
    row = conn.execute(
        """SELECT i.*, s.t_server_recv_ms AS captured_ms
           FROM inferences i
           LEFT JOIN snapshots s ON s.id = i.snapshot_id
           ORDER BY i.t_server_ms DESC, i.id DESC LIMIT 1"""
    ).fetchone()
    if row is None:
        return ("还没有任何图像识别结果。可以先说说“拍张照”获取画面，"
                "再问“识别结果”。")
    inf = dict(row)
    eff, _st = vision.effective_label(conn, inf["snapshot_id"])
    return vision.human_line(inf, corrected=(eff if _st == "corrected" else None),
                             captured_ms=inf.get("captured_ms"))


def recapture_answer(conn, text, intent):
    """第8周：重新采集 —— 对同一台设备再发一条 image 指令（补拍一张）。

    复用 image 指令通道与终态守卫：新请求 = 新 request_id = 新图，
    上次成功图像永远不可能被标为这次重拍的结果。
    """
    snap = conn.execute(
        "SELECT * FROM snapshots ORDER BY t_server_recv_ms DESC, id DESC LIMIT 1"
    ).fetchone()
    mac = intent.get("device_mac")
    if snap is not None and snap["device_mac"]:
        mac = snap["device_mac"]           # 重拍默认对"刚才那张图"的设备
    if not mac:
        return {"intent": intent, "answer": "还没有可重拍的画面。",
                "command": None, "error_code": None}
    # 第16周第二轮任务测试的优先修复（交互层·误触发与恢复）：
    # 设备"一次只干一件事"，同设备上已有未终结指令时再下发一条只会堆积排队。
    # 同伴 T7C 连说两次"重拍"→ commands 1→2，后续"拍张照"被旧指令占位。
    # 这里改为明确告知当前在跑哪条、怎么恢复，不再重复下发第二条。
    live = conn.execute(
        "SELECT * FROM commands WHERE device_mac=? AND op IN ('capture','image')"
        " AND state IN ('pending','claimed','running')"
        " ORDER BY t_created_ms ASC, rowid ASC LIMIT 1", (mac,)
    ).fetchone()
    if live is not None:
        lc = commands.to_dict(live, now=commands.now_ms())
        return {
            "intent": intent,
            "answer": ("当前已有指令 %s 在进行中（%s），没有重复下发第二条重拍指令；"
                       "先等它完成，或说“取消”停掉它再重拍。"
                       % (lc["request_id"], lc["state_text"])),
            "command": None, "error_code": "task_busy",
        }
    token = "ast-" + secrets.token_hex(8)
    try:
        row, deduped = commands.create(conn, device_mac=mac, op="image",
                                       params={}, client_token=token,
                                       note="assistant recapture: " + text[:120],
                                       created_by="assistant")
    except commands.CommandError as exc:
        return {"intent": intent, "answer": "下发失败：%s" % exc.message,
                "command": None, "error_code": exc.code}
    cmd = commands.to_dict(row, now=commands.now_ms(),
                           events=commands.events_of(conn, row["request_id"]))
    rid = cmd["request_id"]
    if deduped:
        answer = "重拍请求刚提交过，未重复下发：仍是指令 %s（%s）。" % (
            rid, cmd["state_text"])
    else:
        answer = ("已受理：重拍指令 %s 已下发（设备 %s，最迟约 %d 秒领取）。"
                  "新画面会带上新的采集时刻，不会和上一张混在一起。"
                  % (rid, mac, cmd["ttl_ms"] // 1000))
    return {"intent": intent, "answer": answer, "command": cmd, "error_code": None}


def ask_ignore_answer(conn):
    """第9周：用户对"要重拍吗"回答"忽略/不用"——关闭询问、进入冷却期。

    "拒绝后不反复打扰"的落地：ignored 状态 + VISION_ASK_COOLDOWN_MS 冷却窗口，
    冷却期内任何新画面都不会再自动发起重拍询问。
    """
    rows = vision.pending_asks(conn, limit=5)
    if not rows:
        return "当前没有待确认的重拍询问。"
    a = rows[0]
    snap = conn.execute("SELECT * FROM snapshots WHERE id=?",
                        (a["snapshot_id"],)).fetchone()
    if snap is None:
        return "那条询问对应的画面已不在（可能已被最少保留清理），无需处理。"
    try:
        vision.decide_ask(conn, dict(snap), "ignore")
    except vision.VisionError as exc:
        return "处理失败：%s" % exc.message
    # 第12周：忽略是有限反馈之一，记入反馈记录（带规则版本与配置版本）
    remind.record_feedback(conn, snap["device_mac"] or remind._GLOBAL,
                           "ignore", channel="vision_ask",
                           round_id="ask:%d" % a["id"],
                           detail="user_text: 忽略")
    return ("好的，本轮不再打扰：已忽略这次重拍询问，"
            "冷却期（%d 分钟）内同类画面不会重复询问。"
            % (vision.VISION_ASK_COOLDOWN_MS // 60000))


def source_status_answer(conn):
    """第10周：多源状态人话（定位/惯性/网络 → 未尝试/失败/成功/陈旧）。

    只读，不新发指令；口径落在 server/sources.answer（补传按原观测时间、
    no_fix 不是设备故障、无证据不补造位置）。
    """
    row = conn.execute(
        "SELECT device_mac FROM batches ORDER BY id DESC, rowid DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return "还没有任何设备上报过数据，无从谈起各源状态。"
    return "多源状态：%s" % sources.answer(conn, row["device_mac"])


# ---------------------------------------------------------------- 第12周：提醒偏好
def _latest_mac(conn):
    row = conn.execute(
        "SELECT device_mac FROM batches ORDER BY id DESC, rowid DESC LIMIT 1"
    ).fetchone()
    return row["device_mac"] if row else None


def remind_off_answer(conn):
    """用户说"这次不用提醒" → 关闭本轮主动提醒（显式规则，可恢复默认）。

    只按显式规则调整：不动模型、不自动个性化；配置版本 +1，回退记录留档。
    """
    mac = _latest_mac(conn) or remind._GLOBAL
    out = remind.apply_pref(conn, mac, "vision_ask", "off", source="user_text",
                            note="这次不用提醒")
    return ("好的，已记住：本轮起不再主动提醒（配置版本 v%d）。"
            "想恢复就说“恢复默认提醒”。" % out["config_version"])


def remind_later_answer(conn):
    """用户说"稍后再说" → 进入稍后窗口（snooze），窗口内不主动打扰。"""
    mac = _latest_mac(conn) or remind._GLOBAL
    out = remind.apply_pref(conn, mac, "vision_ask", "later", source="user_text",
                            note="稍后再说")
    return ("好的，稍后 %d 分钟再提醒（配置版本 v%d）。"
            % (remind.REMIND_LATER_MS // 60000, out["config_version"]))


def remind_restore_answer(conn):
    """用户说"恢复默认提醒" → 配置版本回退：清掉本轮偏好，回到默认规则。"""
    mac = _latest_mac(conn) or remind._GLOBAL
    out = remind.apply_pref(conn, mac, "vision_ask", "restore",
                            source="user_text", note="恢复默认提醒")
    return ("已恢复默认提醒设置（配置版本 v%d → v%d，回退记录已留档）。"
            % (out["prev_version"], out["config_version"]))


def remind_review_answer(conn):
    """查看本轮提醒偏好与反馈记录（只读，不改任何状态）。"""
    mac = _latest_mac(conn) or remind._GLOBAL
    v = remind.view(conn, mac)
    p = v["channels"]["vision_ask"]
    if p["value"] == "snooze" and p["until_ms"]:
        remain = max(0, p["until_ms"] - int(time.time() * 1000))
        state = "稍后提醒（剩余 %d 分钟）" % (remain // 60000)
    else:
        state = {"on": "按默认规则提醒（开）",
                 "off": "已关闭（本轮不主动提醒）"}.get(p["value"], p["value"])
    counts: "dict[str, int]" = {}
    for r in remind.list_feedback(conn, limit=200):
        counts[r["verb"]] = counts.get(r["verb"], 0) + 1
    parts = ("提醒偏好（规则版本 %s，配置版本 v%d）：%s。"
             % (v["rule_version"], v["config_version"], state))
    parts += (" 反馈记录：" + "、".join("%s %d 次" % (k, n)
                                       for k, n in sorted(counts.items()))
              if counts else " 还没有任何反馈记录。")
    parts += " 关闭说“这次不用提醒”，恢复说“恢复默认提醒”。"
    return parts


def context_answer(conn):
    """第11周：把多源证据组织成"已知事实＋待确认信息"的可解释上下文。

    只读，不新发指令；三层口径（原始观测/派生状态/交互决策）与当堂验证
    （遮挡≠危险、陈旧≠当前位置、推断与观测明确区分）落在 server/context.answer。
    """
    row = conn.execute(
        "SELECT device_mac FROM batches ORDER BY id DESC, rowid DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return "还没有任何设备上报过数据，无从谈起上下文。"
    return "设备上下文：%s" % context.answer(conn, row["device_mac"])


def status_answer(conn):
    """查询最近一条采集/图像指令的真实状态（只读，不新发指令）。"""
    commands.sweep(conn)   # 先把超期未领/执行超时结算掉，再回答
    row = conn.execute(
        "SELECT * FROM commands WHERE op IN ('capture','image')"
        " ORDER BY t_created_ms DESC, rowid DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return "还没有下发过采集或图像指令。"
    c = commands.to_dict(row)
    rid = c["request_id"]
    st = c["state"]
    is_img = c["op"] == "image"
    kind = "图像" if is_img else "采集"
    if st == "pending":
        return "%s指令 %s 仍在等待设备领取。" % (kind, rid)
    if st in ("claimed", "running"):
        pct = c["progress"] if c["progress"] is not None else "—"
        base = "设备正在执行%s（进度 %s%%）。" % (
            "图像采集" if is_img else "采集", pct)
        # 第16周第二轮任务测试的优先修复（交互层·状态理解）：
        # 忙态下"画面不可用但不询问"是最容易让用户看不懂的状态——原回答只说
        # "正在执行采集（进度 —%）"，既没提刚看过的画面不可用，也没给下一步。
        # 同伴 T6 三人全部失败、Q2 全靠"请稍候"自己猜动作。此处补上"为什么不问"
        # 与可执行的恢复动作（等 / 取消 / 之后再重拍），不改变任何询问资格判定。
        snap = conn.execute(
            "SELECT * FROM snapshots ORDER BY t_server_recv_ms DESC, id DESC LIMIT 1"
        ).fetchone()
        if snap is not None:
            usable_ok, usable_why = vision.usable(conn, snap["id"])
            _elig, why, _ask = vision.ask_eligibility(conn, snap)
            # 只有"确实判为不可用"且被忙态挡住才补话；no_inference（还没分析）
            # 时不能凭空说画面不可用——与项目"无证据不补造"口径一致。
            if (why == "task_busy" and not usable_ok
                    and usable_why != "no_inference"):
                base += (" 刚看的画面可能不太可用，但设备正忙，暂时不询问是否重拍；"
                         "等当前任务结束，或说“取消”停掉它，再问我状态或说“重拍”。")
        return base
    if st == "done":
        if is_img:
            r = c.get("result") or {}
            if r.get("captured_at_ms"):
                src = "回放" if r.get("source") == "replay" else "实拍"
                base = ("图像采集完成：服务端 %s 收到画面（%s）。"
                        % (_fmt_clock(r["captured_at_ms"]), src))
                # 第9周：画面不可用 → 主动询问"要重拍吗"（反馈优先级与冷却见
                # vision.ask_eligibility；已有询问时照常提示可表态）
                if r.get("image_id"):
                    snap = snapshots.get(conn, r["image_id"])
                    if snap is not None:
                        elig, _why, ask = vision.ask_eligibility(conn, snap)
                        if elig:
                            return base + " 画面可能不太可用，要重拍一张吗？（说“重拍”或“忽略”）"
                        if ask is not None and ask["state"] == "open":
                            return base + " 要重拍一张吗？（说“重拍”或“忽略”）"
                return base
            return "设备报告图像完成，但服务端没有收到图像。"   # 自查，绝不凭空报成功
        if c["n_samples"] and c["n_samples"] > 0:
            extra = ("，设备自报 %d 条" % c["n_samples_device"]) \
                if c["n_samples_device"] else ""
            return "采集完成：服务端实收 %d 条样本%s。" % (c["n_samples"], extra)
        return "设备报告完成，但服务端没有收到任何新样本。"   # 自查 n_samples，绝不凭空报成功
    if st == "failed":
        code = c["error_code"] or ""
        if is_img and code in IMAGE_FAIL_TEXT:
            return "%s失败：%s。" % (kind, IMAGE_FAIL_TEXT[code])
        return "%s失败：%s" % (kind, c["error_message"] or code or "未知原因")
    if st == "expired":
        return "%s指令 %s 超期未被设备领取（设备离线或固件未更新？）。" % (kind, rid)
    if st == "timeout":
        return "%s指令 %s 执行超时，没有任何结果回执。" % (kind, rid)
    if st == "cancelled":
        return "%s指令 %s 已被撤销。" % (kind, rid)
    return "%s指令 %s 当前状态：%s。" % (kind, rid, c["state_text"])


def _sync_reminder_ctx(conn, context_id):
    """第12周（补齐）：把提醒偏好的最新生效值写进会话短期上下文。

    权威仍是 reminder_prefs 表；这里只让同一会话的下一轮能立刻读到
    "我刚关过提醒"，不必等客户端再问一次接口。写不进上下文不影响功能本身。
    """
    try:
        mac = _latest_mac(conn) or remind._GLOBAL
        p = remind.get_pref(conn, mac, "vision_ask")
        task_context.set_reminder(
            context_id,
            p["value"] if p else remind.DEFAULT_PREF,
            p["config_version"] if p else None)
    except Exception:
        pass


# ---------------------------------------------------------------- 对外入口
def _observe_active_terminal(conn, ctx):
    """懒结算：会话里挂着的采集指令若已进终态，记录完成延迟并清空 active。

    跟 status/命令列表一样的"轮询时顺手结账"思路：不需要后台线程，
    任何一次后续对话或 context 查询都会把时序账结掉。
    """
    active = ctx.get("active")
    if not active:
        return
    rid = active["request_id"]
    try:
        c = commands.get_command(conn, rid, with_events=False)
    except commands.CommandError:
        return
    if c["state"] in commands.TERMINAL:
        t_terminal = c.get("t_finished_ms") or commands.now_ms()
        task_context.observe_terminal(ctx["context_id"], rid, t_terminal)


def _cn_num(s) -> int | None:
    table = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5,
             "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
    if s.isdigit():
        return int(s)
    return table.get(s)


def _resolve_pick_device(text, intent, devices):
    """澄清"选哪台设备"的后续输入：
    直接给 MAC → 用之；说"第 N 台 / N 号" → 取排序后第 N 台。解析不了返回 None。"""
    mac = extract_mac(text)
    if mac:
        return {**intent, "device_mac": mac} if mac in devices else None
    m = re.search(r"第\s*([一二三四五六七八九十\d两]+)\s*台", text or "")
    if not m:
        m = re.search(r"([一二三四五六七八九十\d两]+)\s*号", text or "")
    if m:
        idx = _cn_num(m.group(1))
        if idx and 1 <= idx <= len(devices):
            return {**intent, "device_mac": sorted(devices)[idx - 1]}
    return None


def _cancel_answer(conn, ctx):
    """第6周取消：未领取的采集指令真撤销；已领取/执行中的停止关注；回空闲。"""
    ctx_id = ctx["context_id"]
    active = ctx.get("active")
    rid = (active or {}).get("request_id")
    if not rid:
        task_context.mark_cancelled(ctx_id)
        return "当前没有进行中的任务，已回到空闲。"
    try:
        c = commands.get_command(conn, rid, with_events=False)
    except commands.CommandError:
        task_context.mark_cancelled(ctx_id, rid)
        return "之前关联的采集指令已不存在，已回到空闲。"
    st = c.get("state")
    if st == "pending":
        try:
            commands.cancel(conn, rid, actor="voice")
        except commands.CommandError:
            pass        # 与设备领取竞态，按已领取处理
        else:
            task_context.mark_cancelled(ctx_id, rid)
            return "已撤销采集指令 %s，不会再有结果播报。" % rid
    if st in ("claimed", "running"):
        task_context.mark_cancelled(ctx_id, rid)
        return "设备已在执行采集，无法中途撤销；已停止关注该任务，迟到结果不会播报。"
    # 终态：本来就是结束的，把时序账结掉再回空闲
    t_terminal = c.get("t_finished_ms") or commands.now_ms()
    task_context.observe_terminal(ctx_id, rid, t_terminal)
    task_context.mark_cancelled(ctx_id, rid)
    return "该任务已经结束（%s），无需取消，已回到空闲。" % (c.get("state_text") or st)


def _execute(conn, text, intent, devices, ctx, t0):
    """按意图分支执行，返回 (intent, answer, command, error_code)。

    ctx 为 None 时与第 4/5 周行为完全一致（无会话上下文）。
    """
    ctx_id = ctx["context_id"] if ctx else None
    action = intent["action"]

    if action == "cancel":
        if ctx_id is None:
            return intent, "当前没有会话上下文，无任务可取消。", None, None
        ans = _cancel_answer(conn, ctx)
        task_context.log_event(ctx_id, "cancel_intent")
        return intent, ans, None, None

    if action == "clarify":
        answer = intent["reason"]
        if ctx_id is not None and "多台" in answer:
            # 澄清是"哪台设备"，挂起的必须是可执行的采集意图（device 待补），
            # 不是本轮这个 clarify 意图本身。
            pending_intent = {"action": "collect", "device_mac": None,
                              "params": intent.get("params", {}),
                              "reason": intent["reason"]}
            task_context.set_pending(ctx_id, "pick_device", 2, intent["reason"],
                                     pending_intent)
            task_context.log_event(ctx_id, "clarify_asked")
        return intent, answer, None, None

    if action == "refuse":
        return intent, intent["reason"], None, None

    if action == "status":
        return intent, status_answer(conn), None, None

    if action == "source_status":
        return intent, source_status_answer(conn), None, None

    if action == "context":
        return intent, context_answer(conn), None, None

    if action == "query":
        return intent, query_answer(conn, intent), None, None

    if action == "collect":
        out = collect_answer(conn, text, intent)
        if ctx_id is not None and out.get("command"):
            rid = out["command"]["request_id"]
            task_context.set_active(ctx_id, rid, "capture",
                                    out["command"].get("t_created_ms") or t0)
            task_context.log_event(ctx_id, "collect_issued", rid)
        return intent, out["answer"], out["command"], out["error_code"]

    if action == "image":
        out = image_answer(conn, text, intent)
        if ctx_id is not None and out.get("command"):
            rid = out["command"]["request_id"]
            task_context.set_active(ctx_id, rid, "image",
                                    out["command"].get("t_created_ms") or t0)
            task_context.log_event(ctx_id, "image_issued", rid)
        return intent, out["answer"], out["command"], out["error_code"]

    if action == "image_result":
        return intent, image_result_answer(conn), None, None

    if action == "recapture":
        out = recapture_answer(conn, text, intent)
        if ctx_id is not None and out.get("command"):
            rid = out["command"]["request_id"]
            task_context.set_active(ctx_id, rid, "image",
                                    out["command"].get("t_created_ms") or t0)
            task_context.log_event(ctx_id, "recapture_issued", rid)
        return intent, out["answer"], out["command"], out["error_code"]

    if action == "ask_ignore":
        return intent, ask_ignore_answer(conn), None, None

    if action == "remind_off":
        return intent, remind_off_answer(conn), None, None

    if action == "remind_later":
        return intent, remind_later_answer(conn), None, None

    if action == "remind_restore":
        return intent, remind_restore_answer(conn), None, None

    if action == "remind_review":
        return intent, remind_review_answer(conn), None, None

    return intent, "无法理解这条请求，请换种说法。", None, None


def _answer(conn, ctx, text, devices, t0):
    """先看有没有挂起的澄清；有则优先解决它对得上号的输入，否则正常解析。"""
    if ctx is not None:
        pending = ctx.get("pending")
        if pending and pending["kind"] == "pick_device":
            resolved = _resolve_pick_device(text, pending["intent"], devices)
            if resolved is None:
                kw = _keyword_action(text)
                if kw in ("collect", "query", "cancel", "image"):
                    # 用户在澄清中途改主意 / 换任务 / 喊停：新意图优先，
                    # 挂起的澄清直接作废（防止旧问题的答案覆盖新任务）。
                    task_context.clear_pending(ctx["context_id"])
                    task_context.log_event(ctx["context_id"], "clarify_abandoned",
                                           detail=kw)
                    intent = parse_intent(text, devices)
                    return _execute(conn, text, intent, devices, ctx, t0)
                rounds = pending["rounds_left"] - 1
                if rounds <= 0:
                    task_context.clear_pending(ctx["context_id"])
                    task_context.log_event(ctx["context_id"], "clarify_exhausted")
                    return ({"action": "clarify", "device_mac": None, "params": {},
                             "reason": "澄清次数用完"},
                            pending["question"] + " 算了，请重新完整说一遍："
                            "要重新采集就说“重新采集”，要查看数据就说“查看数据”。",
                            None, None)
                task_context.set_pending(ctx["context_id"], "pick_device", rounds,
                                         pending["question"], pending["intent"])
                task_context.log_event(ctx["context_id"], "clarify_again",
                                       detail="rounds_left=%d" % rounds)
                return (pending["intent"],
                        "再确认一次：" + pending["question"]
                        + "（还能再答 %d 次）" % rounds, None, None)
            task_context.clear_pending(ctx["context_id"])
            task_context.log_event(ctx["context_id"], "clarify_resolved",
                                   detail=resolved["device_mac"])
            return _execute(conn, text, resolved, devices, ctx, t0)
    intent = parse_intent(text, devices)
    return _execute(conn, text, intent, devices, ctx, t0)


def chat(conn, text, context_id=None):
    """一次自然语言对话。返回 {intent, answer, command, error_code[, context]}。

    提供 context_id 时启用第 6 周会话上下文：有限多轮澄清、取消、迟到结果
    隔离（epoch）、request_id 关联日志与计时都挂在会话上；context 视图随响应返回。
    只有会改变设备行为/状态的动作（collect / image / cancel）需要 CONTROL_TOKEN，
    由 app 层在拿到 result 后按其 intent.action 校验。
    """
    devices = known_devices(conn)
    t0 = commands.now_ms()
    ctx = task_context.get(context_id, create=True) if context_id else None
    if ctx is not None:
        task_context.touch(ctx["context_id"])
        _observe_active_terminal(conn, ctx)
        task_context.log_event(ctx["context_id"], "chat_in",
                               request_id=None, detail=text[:60])
        if not task_context.push_turn(ctx["context_id"], "user", text):
            task_context.drop(ctx["context_id"])
            return {"intent": {"action": "refuse", "device_mac": None,
                               "params": {}, "reason": "轮次超限"},
                    "answer": "这次对话的轮数已到上限，请重新发起（会清空本轮上下文）。",
                    "command": None, "error_code": None}

    intent, answer, command, error_code = _answer(conn, ctx, text, devices, t0)

    if ctx is not None and str(intent.get("action", "")).startswith("remind_"):
        # 第12周（补齐）：偏好变更后立即更新会话短期上下文（本轮选择立即可读）
        _sync_reminder_ctx(conn, ctx["context_id"])

    if ctx is not None:
        ttff = commands.now_ms() - t0
        task_context.set_first_feedback(ctx["context_id"], t0, ttff)
        task_context.log_event(ctx["context_id"], "chat_out", detail="ttff_ms=%d" % ttff)
        ctx_view = task_context.public_view(ctx["context_id"])
        out = {"intent": intent, "answer": answer, "command": command,
               "error_code": error_code, "context": ctx_view}
    else:
        out = {"intent": intent, "answer": answer, "command": command,
               "error_code": error_code}
    return out