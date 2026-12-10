"""第5周：语音链路 —— 板端录一段音频传上来，服务端识别成文本、复用第4周助手，
再把回答合成为语音。板子没有喇叭，所以"播报"的落点由 playback_location 决定
（默认 = 操作电脑浏览器），并且必须拿到播放回执才算"已播报"。

三条与仓库既有口径一致的原则：

  - **语音只是第4周入口的一个新前端。** 识别出的文本原样喂给 assistant.ask()，
    意图翻译 / 白名单 / 结构化错误一字不改；这里不存在第二套任务处理。
  - **密钥留服务端。** 板子只录音、只上传裸字节；ASR/TTS 由服务端调授权语言服务，
    复用 assistant 的 base_url / api key 配置。
  - **没有播报证据，就不说"已播报"。** 由谁播、播没播完，都要有回执，
    否则状态停在 playback_verified=0，界面如实显示。

没有语言服务 key 时：ASR 走不了（这是真事实，不假装），但
  - 文字入口（/api/v1/assistant/ask）始终可用；
  - 自动化测试与离线演示用 engine=stub（本地合成一段音，链路本身可端到端验证）。
"""

import hashlib
import io
import json
import math
import os
import struct
import time
import wave

import httpx

import assistant
import commands
import db
from commands import BOOT_RE, FW_RE, MAC_RE, CommandError, now_ms

VERSION = "0.5.0"

# 单段录音上限：16kHz/16bit/单声道 约 32KB/秒，8 秒约 256KB，2MB 足够宽松，
# 又能挡住"误传一整段内存"这种把磁盘写爆的情况。
AUDIO_MAX_BYTES = 2 * 1024 * 1024
# 少于这个时长基本是误触/空录，直接判 audio_too_short，不送去识别。
MIN_AUDIO_MS = 300
# 识别置信度阈值。低于它不硬猜，回 asr_low_confidence 让用户确认或改用文字入口。
# None（服务未返回置信度）不参与判定。
ASR_MIN_CONFIDENCE = 0.40

DEFAULT_SAMPLE_RATE = 16000


class VoiceError(Exception):
    """语音链路的业务错误。code 会原样进结构化错误的 error.code。"""

    def __init__(self, code, message=None, http_status=400, **extra):
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.http_status = http_status
        self.extra = extra

    def to_error(self):
        e = {"code": self.code, "message": self.message}
        e.update(self.extra)
        return e


# 与第4周 ERROR_CATALOG 同构：每个错误码有 level 与默认话术。
# 放在这里而不是 assistant，是因为它们是"语音这一段"特有的失败。
VOICE_ERRORS = {
    "no_audio":          ("info",  "没听到声音（录到 0 字节或全是静音）"),
    "audio_too_short":   ("info",  "录音太短，基本是误触"),
    "audio_not_found":   ("warn",  "指定的录音不存在"),
    "not_wav":           ("warn",  "上传的不是 WAV（缺少 RIFF/WAVE 魔数）"),
    "audio_too_large":   ("warn",  "音频超过大小上限"),
    "asr_unavailable":   ("error", "未配置语音识别服务，无法把音频转成文本；文字入口仍可用"),
    "asr_failed":        ("error", "语音识别服务返回错误"),
    "asr_timeout":       ("error", "语音识别服务超时"),
    "asr_low_confidence":("info",  "识别置信度过低，不硬猜，请确认或改用文字入口"),
    "tts_unavailable":   ("error", "未配置语音合成服务，本轮只回文字"),
    "tts_failed":        ("error", "语音合成失败，本轮只回文字"),
}


def _voice_error(code, message=None, **extra):
    level, desc = VOICE_ERRORS.get(code, ("error", code))
    e = {"code": code, "level": level, "message": message or desc}
    for k, v in extra.items():
        if v is not None:
            e[k] = v
    return e


# ============================================================ 配置
def _llm_cfg():
    return assistant.llm_config()


def asr_config():
    cfg = _llm_cfg()
    return {
        "api_key": cfg["api_key"],
        "base_url": cfg["base_url"],
        "model": os.environ.get("ASR_MODEL") or "whisper-1",
        "timeout_s": float(os.environ.get("VOICE_ASR_TIMEOUT_S") or "20"),
        "enabled": cfg["enabled"],
    }


def tts_config():
    cfg = _llm_cfg()
    return {
        "api_key": cfg["api_key"],
        "base_url": cfg["base_url"],
        "model": os.environ.get("TTS_MODEL") or "gpt-4o-mini-tts",
        "voice": os.environ.get("TTS_VOICE") or "alloy",
        "timeout_s": float(os.environ.get("VOICE_TTS_TIMEOUT_S") or "20"),
        "enabled": cfg["enabled"],
    }


def asr_available():
    cfg = asr_config()
    return bool(cfg["enabled"] and cfg["api_key"])


def tts_available():
    cfg = tts_config()
    return bool(cfg["enabled"] and cfg["api_key"])


# ============================================================ 表结构
SCHEMA = """
CREATE TABLE IF NOT EXISTS audio (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    device_mac       TEXT NOT NULL,
    boot_id          TEXT NOT NULL,
    fw_version       TEXT,
    -- audio_seq 在"本次启动"内自增，配合 boot_id 构成幂等键：
    -- 上传重试撞上自己上一次的成功记录时返回原来那条，不新增。
    audio_seq        INTEGER NOT NULL,
    t_device_ms      INTEGER,
    hold_ms          INTEGER,          -- 板端这次按住说话的时长（设备侧事实）
    press_seq        INTEGER,          -- 触发它的按键序号
    -- 音频来源：board_mic（板上麦克风，真采集）/ pc_mic（用电脑录音补验）。
    -- 这是课程提交要求的"音频来源记录"，必须逐条落库。
    source           TEXT,
    sample_rate      INTEGER NOT NULL DEFAULT 16000,
    channels         INTEGER NOT NULL DEFAULT 1,
    bits_per_sample  INTEGER NOT NULL DEFAULT 16,
    audio_ms         INTEGER,
    request_id       TEXT,
    ntp_synced       INTEGER NOT NULL DEFAULT 0,
    ntp_sync_age_s   INTEGER,
    t_device_ntp_ms  INTEGER,
    t_server_recv_ms INTEGER NOT NULL, -- 权威时间：服务端收到的时刻
    n_bytes          INTEGER NOT NULL,
    sha256           TEXT NOT NULL,
    path             TEXT NOT NULL,
    source_ip        TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_audio_seq
    ON audio (device_mac, boot_id, audio_seq);
CREATE INDEX IF NOT EXISTS idx_audio_recv ON audio (t_server_recv_ms DESC);

-- 一次"语音往返"的完整溯源：来源、识别、任务、合成、播放。
-- 这就是课程要求的"音频来源与运行位置记录"。
CREATE TABLE IF NOT EXISTS voice_log (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    t_server_recv_ms   INTEGER NOT NULL,
    device_mac         TEXT,
    audio_id           INTEGER,
    audio_source       TEXT,
    sample_rate        INTEGER,
    audio_bytes        INTEGER,
    audio_ms           INTEGER,
    asr_engine         TEXT,
    asr_ms             INTEGER,
    asr_confidence     REAL,
    asr_text           TEXT,
    intent             TEXT,
    ok                 INTEGER,
    answer             TEXT,
    request_id         TEXT,
    tts_engine         TEXT,
    tts_ok             INTEGER NOT NULL DEFAULT 0,
    tts_bytes          INTEGER,
    tts_path           TEXT,
    tts_mime           TEXT,
    -- 播报落点：pc_browser（操作电脑浏览器，默认）/ board_speaker（外接喇叭）。
    playback_location  TEXT,
    playback_verified  INTEGER NOT NULL DEFAULT 0,
    playback_at_ms     INTEGER,
    error_code         TEXT,
    timeline_json      TEXT
);
CREATE INDEX IF NOT EXISTS idx_voice_recv ON voice_log (t_server_recv_ms DESC);
"""


def migrate(conn):
    """给已建过的表补后加的列。现在没有要补的；函数先立住"升级不删库"的规矩。"""
    return conn


def init_schema(conn):
    conn.executescript(SCHEMA)
    migrate(conn)
    conn.commit()
    return conn


# ============================================================ 录音入库
def _validate(*, device_mac, boot_id, fw_version, audio_seq):
    mac = (device_mac or "").strip().upper()
    if not MAC_RE.match(mac):
        raise CommandError("device_mac 格式非法：%r（应为 AA:BB:CC:DD:EE:FF）"
                           % device_mac, "bad_mac")
    boot = (boot_id or "").strip()
    if not BOOT_RE.match(boot):
        raise CommandError("boot_id 格式非法：%r" % boot_id, "bad_boot_id")
    fw = (fw_version or "").strip() or None
    if fw is not None and not FW_RE.match(fw):
        raise CommandError("fw_version 格式非法：%r" % fw_version, "bad_fw")
    try:
        seq = int(audio_seq)
    except (TypeError, ValueError):
        raise CommandError("audio_seq 必须是整数，收到 %r" % audio_seq, "bad_audio_seq")
    if seq < 0:
        raise CommandError("audio_seq 不能为负：%r" % audio_seq, "bad_audio_seq")
    return mac, boot, fw, seq


def wav_duration_ms(data, sample_rate=DEFAULT_SAMPLE_RATE,
                    channels=1, bits_per_sample=16):
    """从 WAV 字节估时长（毫秒）。扣掉 44 字节头，按采样率换算。"""
    bytes_per_s = max(1, int(sample_rate) * int(channels) * int(bits_per_sample) // 8)
    payload = max(0, len(data) - 44)
    return int(round(payload * 1000.0 / bytes_per_s))


def store_audio(conn, *, data, audio_dir, device_mac, boot_id, audio_seq,
                fw_version=None, t_device_ms=None, hold_ms=None, press_seq=None,
                source=None, sample_rate=DEFAULT_SAMPLE_RATE, channels=1,
                bits_per_sample=16, request_id=None, ntp_synced=False,
                ntp_sync_age_s=None, t_device_ntp_ms=None, source_ip=None, now=None):
    """收下一段录音。返回 (row, deduped)。

    deduped=True 表示 (mac, boot_id, audio_seq) 已存在——板端的重试撞上了
    自己上一次的成功上传。"录了几段"这个事实只能由板上的序号决定。
    """
    now = now_ms() if now is None else now
    mac, boot, fw, seq = _validate(device_mac=device_mac, boot_id=boot_id,
                                   fw_version=fw_version, audio_seq=audio_seq)
    if not data:
        raise CommandError("音频字节为空", "empty_audio")
    # 魔数校验：服务端不接受"随便一段字节"冒充 WAV。收下非 WAV 到识别时才炸，
    # 更难定位是谁传的。
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise CommandError(
            "不是 WAV（缺少 RIFF/WAVE 魔数），收到 %d 字节" % len(data), "not_wav")

    existing = conn.execute(
        "SELECT * FROM audio WHERE device_mac=? AND boot_id=? AND audio_seq=?",
        (mac, boot, seq),
    ).fetchone()
    if existing is not None:
        return existing, True

    digest = hashlib.sha256(data).hexdigest()
    audio_dir.mkdir(parents=True, exist_ok=True)
    name = digest[:24] + ".wav"
    path = audio_dir / name
    if not path.exists():
        tmp = audio_dir / (name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)

    dur = wav_duration_ms(data, sample_rate, channels, bits_per_sample)

    cur = conn.execute(
        """INSERT INTO audio
           (device_mac, boot_id, fw_version, audio_seq, t_device_ms, hold_ms,
            press_seq, source, sample_rate, channels, bits_per_sample, audio_ms,
            request_id, ntp_synced, ntp_sync_age_s, t_device_ntp_ms,
            t_server_recv_ms, n_bytes, sha256, path, source_ip)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (mac, boot, fw, seq, t_device_ms, hold_ms, press_seq, source,
         int(sample_rate), int(channels), int(bits_per_sample), dur, request_id,
         1 if ntp_synced else 0, ntp_sync_age_s, t_device_ntp_ms,
         now, len(data), digest, name, source_ip),
    )
    conn.commit()
    return get_audio(conn, cur.lastrowid), False


def get_audio(conn, audio_id):
    return conn.execute("SELECT * FROM audio WHERE id=?", (audio_id,)).fetchone()


def list_audio(conn, *, limit=24, device_mac=None, now=None):
    where, params = [], []
    if device_mac:
        where.append("device_mac = ?")
        params.append(device_mac.strip().upper())
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    params.append(limit)
    rows = conn.execute(
        "SELECT * FROM audio %s ORDER BY t_server_recv_ms DESC, id DESC LIMIT ?"
        % clause, params,
    ).fetchall()
    return [audio_to_dict(r, now) for r in rows]


def audio_to_dict(row, now=None):
    d = dict(row)
    now = now_ms() if now is None else now
    d["ntp_synced"] = bool(d["ntp_synced"])
    d["age_ms"] = now - d["t_server_recv_ms"]
    d["t_trust"] = db.trust_level(d["ntp_synced"], d["ntp_sync_age_s"])
    d["url"] = "/api/v1/audio/%d" % d["id"]
    return d


def audio_stats(conn, now=None):
    now = now_ms() if now is None else now
    row = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(n_bytes),0) AS bytes,"
        " COALESCE(SUM(audio_ms),0) AS ms, MAX(t_server_recv_ms) AS last_ms FROM audio"
    ).fetchone()
    return {
        "total": row["n"],
        "total_bytes": row["bytes"],
        "total_ms": row["ms"],
        "last_age_ms": (now - row["last_ms"]) if row["last_ms"] is not None else None,
    }


# ============================================================ 识别（ASR）
def transcribe(data, *, engine="auto", stub_text=None, stub_confidence=None,
               sample_rate=DEFAULT_SAMPLE_RATE):
    """把一段 WAV 变成文本。返回 dict {text, confidence, engine, ms}。

    engine:
      service -> 强制走授权语言服务；没有 key 直接 asr_unavailable
      stub    -> 不联网，返回固定样例（离线演示 / 自动化测试用）
      auto    -> 有 key 走 service，否则 asr_unavailable（不假装能识别）
    """
    if engine not in ("auto", "service", "stub"):
        raise VoiceError("asr_failed", "未知的识别引擎：%r" % engine)
    started = time.time()
    if engine == "stub" or (engine == "auto" and not asr_available() and stub_text is not None):
        text = (stub_text or "查看上次数据").strip()
        conf = 0.95 if stub_confidence is None else float(stub_confidence)
        return {"text": text, "confidence": conf, "engine": "stub",
                "ms": int((time.time() - started) * 1000)}
    cfg = asr_config()
    if not cfg["enabled"]:
        raise VoiceError("asr_unavailable", "ASSISTANT_LLM_ENABLED=0，识别通道关闭")
    if not cfg["api_key"]:
        raise VoiceError("asr_unavailable",
                         "未配置 OPENAI_API_KEY，无法识别音频；文字入口仍可用")
    url = cfg["base_url"] + "/audio/transcriptions"
    files = {"file": ("audio.wav", data, "audio/wav")}
    form = {"model": cfg["model"], "response_format": "json"}
    headers = {"Authorization": "Bearer " + cfg["api_key"]}
    try:
        resp = httpx.post(url, data=form, files=files, headers=headers,
                          timeout=cfg["timeout_s"])
    except httpx.TimeoutException:
        raise VoiceError("asr_timeout", "识别服务 %.0fs 未返回" % cfg["timeout_s"])
    except Exception as exc:  # noqa: BLE001
        raise VoiceError("asr_failed", "识别请求异常：%s: %s" % (type(exc).__name__, exc))
    if resp.status_code != 200:
        raise VoiceError("asr_failed",
                         "识别服务返回 %d：%s" % (resp.status_code, resp.text[:200]))
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001
        raise VoiceError("asr_failed", "识别服务返回的不是 JSON")
    text = (body.get("text") or "").strip()
    if not text:
        raise VoiceError("no_audio", "识别结果为空——没听到有效语音")
    # 置信度：标准转写接口不直接给。拿不到就是 None，不参与阈值判定（不假装知道）。
    conf = body.get("confidence")
    return {"text": text, "confidence": None if conf is None else float(conf),
            "engine": "service", "ms": int((time.time() - started) * 1000)}


# ============================================================ 合成（TTS）
def _tone_wav(text, sample_rate=DEFAULT_SAMPLE_RATE):
    """离线合成一段"说话状"的提示音（不是真人声，但格式合法、能真的播放）。

    用途：没有 TTS key 时让"合成->播放->播放回执"这条路本身可端到端验证。
    时长随文本长度增长，便于测试断言"回答越长、音频越长"。
    """
    dur_s = min(3.0, 0.2 + 0.03 * len(text or ""))
    n = max(1, int(sample_rate * dur_s))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n):
            # 基频随时间轻微起伏 + 两端淡入淡出，听感上不像警报，也不会有爆音。
            f = 220.0 + 40.0 * math.sin(2 * math.pi * 1.5 * i / sample_rate)
            env = min(1.0, i / 200.0) * min(1.0, (n - i) / 200.0)
            v = int(6000 * math.sin(2 * math.pi * f * i / sample_rate) * env)
            frames += struct.pack("<h", v)
        w.writeframes(bytes(frames))
    return buf.getvalue()


def synthesize(text, *, engine="auto", stub_only=False):
    """把文本合成语音。返回 dict {data, mime, engine, ms}。

    engine 语义同 transcribe：
      service -> 强制走授权语言服务；没有 key 直接 tts_unavailable，绝不拿
                 "本机提示音"冒充真人语音（那是谎报能力）。
      stub    -> 本机生成一段合法 WAV，不联网（离线演示 / 自动化测试用）。
      auto    -> 有 key 走 service，否则退到 stub —— 让"合成 -> 播放 -> 回执"
                 这条路在没有 key 的环境里也仍然能端到端验证；但 engine 会如实
                 写成 "stub"，谁也不会以为听到了真人声。
    stub_only=True 是"只准本地合成"，等价于 engine="stub"。
    """
    if stub_only:
        engine = "stub"
    if engine not in ("auto", "service", "stub"):
        raise VoiceError("tts_failed", "未知的合成引擎：%r" % engine)
    started = time.time()

    def _local():
        return {"data": _tone_wav(text), "mime": "audio/wav", "engine": "stub",
                "ms": int((time.time() - started) * 1000)}

    if engine == "stub":
        return _local()

    cfg = tts_config()
    if not (cfg["enabled"] and cfg["api_key"]):
        if engine == "service":
            # 明确点名要服务却拿不到：如实报不可用，不用 stub 顶替。
            if not cfg["enabled"]:
                raise VoiceError("tts_unavailable", "ASSISTANT_LLM_ENABLED=0，合成通道关闭")
            raise VoiceError("tts_unavailable", "未配置 OPENAI_API_KEY，无法合成语音")
        return _local()

    url = cfg["base_url"] + "/audio/speech"
    body = {"model": cfg["model"], "voice": cfg["voice"], "input": text,
            "response_format": "wav"}
    headers = {"Authorization": "Bearer " + cfg["api_key"],
               "Content-Type": "application/json"}
    try:
        resp = httpx.post(url, json=body, headers=headers, timeout=cfg["timeout_s"])
    except httpx.TimeoutException:
        raise VoiceError("tts_failed", "合成服务 %.0fs 未返回" % cfg["timeout_s"])
    except Exception as exc:  # noqa: BLE001
        raise VoiceError("tts_failed", "合成请求异常：%s: %s" % (type(exc).__name__, exc))
    if resp.status_code != 200:
        raise VoiceError("tts_failed",
                         "合成服务返回 %d：%s" % (resp.status_code, resp.text[:200]))
    mime = resp.headers.get("content-type", "audio/wav")
    return {"data": resp.content, "mime": mime, "engine": "service",
            "ms": int((time.time() - started) * 1000)}


# ============================================================ 语音往返（编排）
def _tts_store(audio_dir, data):
    digest = hashlib.sha256(data).hexdigest()
    audio_dir.mkdir(parents=True, exist_ok=True)
    name = "tts-" + digest[:24] + ".wav"
    path = audio_dir / name
    if not path.exists():
        tmp = audio_dir / (name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)
    return name, digest


def voice_ask(conn, *, audio_id, audio_dir, engine="auto", tts_engine=None,
              intent_engine="auto", stub_text=None, stub_confidence=None,
              wait_ms=None, client_token=None, playback_location="pc_browser",
              created_by=None, now=None):
    """语音总入口：录音 -> 识别 -> 第4周助手 -> 合成 -> 返回结构化信封。

    与 assistant.ask 一样：返回值永远是同一个信封，绝不把异常抛给调用方。
    任何一步失败都如实写进 error / tts.error，并落一条 voice_log。
    """
    t0 = now if now is not None else now_ms()
    started = time.time()
    if tts_engine is None:
        # 默认：有 key 走服务，没 key 用 stub 生成合法音频，让播放链路仍可验证。
        tts_engine = "service" if tts_available() else "stub"
    timeline = []

    def mark(state):
        timeline.append({"state": state,
                         "at_ms": int((time.time() - started) * 1000)})

    mark("RECEIVED")
    row = get_audio(conn, audio_id)
    if row is None:
        return _envelope(ok=False, voice_id=None, timeline=timeline, asr=None,
                         intent=None, device_mac=None, answer="找不到这段录音。",
                         tts=None, playback=None, audio_source=None,
                         error=_voice_error("audio_not_found"),
                         trace=_trace(t0, started))
    src = {"where": row["source"] or "unknown", "sample_rate": row["sample_rate"],
           "channels": row["channels"], "bytes": row["n_bytes"],
           "ms": row["audio_ms"], "audio_id": row["id"]}
    device_mac = row["device_mac"]

    if (row["audio_ms"] or 0) < MIN_AUDIO_MS:
        voice_id = _log(conn, t0, device_mac=device_mac, audio_id=row["id"], src=src,
                        timeline=timeline, ok=False,
                        error_code="audio_too_short")
        return _envelope(ok=False, voice_id=voice_id, timeline=timeline, asr=None,
                         intent=None, device_mac=device_mac,
                         answer="录音只有 %d 毫秒，太短了，请按住键多说一句。"
                                % (row["audio_ms"] or 0),
                         tts=None, playback=None, audio_source=src,
                         error=_voice_error("audio_too_short"),
                         trace=_trace(t0, started))

    # ① 识别
    mark("TRANSCRIBING")
    try:
        asr = transcribe(row_bytes(row, audio_dir), engine=engine, stub_text=stub_text,
                         stub_confidence=stub_confidence, sample_rate=row["sample_rate"])
    except VoiceError as ve:
        voice_id = _log(conn, t0, device_mac=device_mac, audio_id=row["id"], src=src,
                        timeline=timeline, ok=False, error_code=ve.code)
        return _envelope(ok=False, voice_id=voice_id, timeline=timeline, asr=None,
                         intent=None, device_mac=device_mac,
                         answer=_friendly_asr_failure(ve.code),
                         tts=None, playback=None, audio_source=src,
                         error=ve.to_error(), trace=_trace(t0, started))

    conf = asr.get("confidence")
    if conf is not None and conf < ASR_MIN_CONFIDENCE:
        # 低置信：不硬猜，也不执行。把识别文本摆出来让用户确认。
        voice_id = _log(conn, t0, device_mac=device_mac, audio_id=row["id"], src=src,
                        timeline=timeline, ok=False, asr=asr,
                        error_code="asr_low_confidence")
        return _envelope(ok=False, voice_id=voice_id, timeline=timeline, asr=asr,
                         intent=None, device_mac=device_mac,
                         answer="我听到的是「%s」，但把握不大（置信度 %.2f）。"
                                "请确认，或改用文字输入。" % (asr["text"], conf),
                         tts=None, playback=None, audio_source=src,
                         error=_voice_error("asr_low_confidence",
                                            confidence=conf, heard=asr["text"]),
                         trace=_trace(t0, started))

    # ② 任务：原样喂给第4周助手，一行调用，不做第二套处理
    mark("THINKING")
    a = assistant.ask(conn, asr["text"], engine=intent_engine, wait_ms=wait_ms,
                      client_token=client_token, created_by=created_by, now=t0)

    # ③ 合成：回答文本 -> 语音。合成失败不阻塞文字回答（课程页要求）。
    mark("SPEAKING")
    tts = {"ok": False, "engine": None, "mime": None, "audio_url": None,
           "bytes": 0, "ms": 0, "error": None}
    tts_path = None
    # 指令还在飞（"重新采集一次"刚下发、设备还没跑完）：此刻**故意不合成**。
    # 现在能合的是"还在等"那句，等设备回执后又要合最终答复——电脑浏览器会先播
    # 一句"还在等"、再播结果，听起来像同一件事播了两遍，而且第一遍是噪音。
    # 只有最终答复才值得合成；在飞期间板子照常显示文字，语音留空。
    pending_capture = ((a.get("error") or {}).get("code") == "device_no_response")
    if not pending_capture:
        try:
            syn = synthesize(a.get("answer") or "", engine=tts_engine)
            name, _digest = _tts_store(audio_dir, syn["data"])
            tts_path = name
            tts.update({"ok": True, "engine": syn["engine"], "mime": syn["mime"],
                        "bytes": len(syn["data"]), "ms": syn["ms"]})
        except VoiceError as ve:
            tts["error"] = ve.to_error()

    mark("DONE" if a.get("ok") else "FAILED")
    voice_id = _log(conn, t0, device_mac=device_mac, audio_id=row["id"], src=src,
                    timeline=timeline, ok=bool(a.get("ok")), asr=asr,
                    intent=a.get("intent"), answer=a.get("answer"),
                    request_id=(a.get("action") or {}).get("request_id"),
                    tts=tts, tts_path=tts_path,
                    error_code=(a.get("error") or {}).get("code"),
                    playback_location=playback_location)
    if tts["ok"]:
        tts["audio_url"] = "/api/v1/voice/%d/tts" % voice_id

    return _envelope(ok=bool(a.get("ok")), voice_id=voice_id, timeline=timeline,
                     asr=asr, intent=a.get("intent"), device_mac=a.get("device_mac"),
                     answer=a.get("answer"), action=a.get("action"), data=a.get("data"),
                     tts=tts, playback={"location": playback_location, "verified": False},
                     audio_source=src, error=a.get("error"),
                     trace=_trace(t0, started), intent_engine=a.get("engine"),
                     assistant_trace=a.get("trace"))


def row_bytes(row, audio_dir):
    path = audio_dir / row["path"]
    if not path.exists():
        raise VoiceError("audio_not_found",
                         "录音元信息在库里，但磁盘文件已丢失：%s" % row["path"],
                         http_status=410)
    return path.read_bytes()


def _friendly_asr_failure(code):
    return {
        "asr_unavailable": "语音识别服务没配置，这次没法把话变成任务；请用文字输入框。",
        "asr_timeout":     "语音识别服务超时了，请重试，或改用文字输入。",
        "asr_failed":      "没听清（识别服务报错），请重说，或改用文字输入。",
        "no_audio":        "没听到声音，请按住键再说一次。",
    }.get(code, "语音识别失败，请改用文字输入。")


# ============================================================ voice_log
def _log(conn, now, *, device_mac, audio_id, src, timeline, ok, asr=None,
         intent=None, answer=None, request_id=None, tts=None, tts_path=None,
         error_code=None, playback_location=None):
    """落一条语音往返记录，返回 voice_log.id。记录失败不阻断主流程。"""
    asr = asr or {}
    tts = tts or {}
    cur = conn.execute(
        """INSERT INTO voice_log
           (t_server_recv_ms, device_mac, audio_id, audio_source, sample_rate,
            audio_bytes, audio_ms, asr_engine, asr_ms, asr_confidence, asr_text,
            intent, ok, answer, request_id, tts_engine, tts_ok, tts_bytes,
            tts_path, tts_mime, playback_location, playback_verified,
            error_code, timeline_json)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (now, device_mac, audio_id, src.get("where"), src.get("sample_rate"),
         src.get("bytes"), src.get("ms"), asr.get("engine"), asr.get("ms"),
         asr.get("confidence"), asr.get("text"), intent, 1 if ok else 0, answer,
         request_id, tts.get("engine"), 1 if tts.get("ok") else 0,
         tts.get("bytes"), tts_path, tts.get("mime"),
         # 播报落点在建记录时就记下（默认 pc_browser）；但 verified 一律先 0，
         # 要等真正的播放回执才置 1。
         playback_location, 0,
         error_code, json.dumps(timeline, ensure_ascii=False)),
    )
    conn.commit()
    return cur.lastrowid


def get_voice(conn, voice_id):
    return conn.execute("SELECT * FROM voice_log WHERE id=?", (voice_id,)).fetchone()


def list_voices(conn, *, limit=30, device_mac=None):
    where, params = [], []
    if device_mac:
        where.append("device_mac = ?")
        params.append(device_mac.strip().upper())
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    params.append(limit)
    rows = conn.execute(
        "SELECT * FROM voice_log %s ORDER BY t_server_recv_ms DESC, id DESC LIMIT ?"
        % clause, params,
    ).fetchall()
    return [voice_to_dict(r) for r in rows]


def record_playback(conn, voice_id, *, verified, location=None, now=None):
    """记录播放回执。verified=True 必须有证据（浏览器 onended / 板上 I2S 播完）。

    没有回执就不改 playback_verified——绝不把"发了音频"当成"播出去了"。
    """
    now = now_ms() if now is None else now
    row = get_voice(conn, voice_id)
    if row is None:
        return None
    sets, params = [], []
    if location:
        sets.append("playback_location=?")
        params.append(location)
    if verified:
        sets.append("playback_verified=1")
        sets.append("playback_at_ms=?")
        params.append(now)
    if sets:
        params.append(voice_id)
        conn.execute("UPDATE voice_log SET %s WHERE id=?" % ", ".join(sets), params)
        conn.commit()
    return get_voice(conn, voice_id)


def voice_to_dict(row):
    d = dict(row)
    d["ok"] = bool(d["ok"]) if d["ok"] is not None else None
    d["tts_ok"] = bool(d["tts_ok"])
    d["playback_verified"] = bool(d["playback_verified"])
    try:
        d["state_timeline"] = json.loads(d.pop("timeline_json") or "[]")
    except Exception:  # noqa: BLE001
        d["state_timeline"] = []
    if d.get("tts_path"):
        d["tts_url"] = "/api/v1/voice/%d/tts" % d["id"]
    return d


def voice_stats(conn, now=None):
    now = now_ms() if now is None else now
    row = conn.execute(
        "SELECT COUNT(*) AS n,"
        " SUM(CASE WHEN ok THEN 1 ELSE 0 END) AS ok_n,"
        " SUM(CASE WHEN playback_verified THEN 1 ELSE 0 END) AS played_n,"
        " MAX(t_server_recv_ms) AS last_ms FROM voice_log"
    ).fetchone()
    return {
        "total": row["n"] or 0,
        "ok": row["ok_n"] or 0,
        "playback_verified": row["played_n"] or 0,
        "last_age_ms": (now - row["last_ms"]) if row["last_ms"] is not None else None,
    }


# ============================================================ 能力自述 / 信封
def info():
    return {
        "ok": True,
        "version": VERSION,
        "actions": list(assistant.ACTIONS),
        "asr": {"engines": ["auto", "service", "stub"], "available": asr_available(),
                "model": asr_config()["model"], "min_confidence": ASR_MIN_CONFIDENCE},
        "tts": {"engines": ["auto", "service", "stub"], "available": tts_available(),
                "model": tts_config()["model"], "voice": tts_config()["voice"]},
        "intent_engines": ["auto", "rules", "llm"],
        "sample_rate": DEFAULT_SAMPLE_RATE,
        "min_audio_ms": MIN_AUDIO_MS,
        "max_audio_bytes": AUDIO_MAX_BYTES,
        "playback_locations": ["pc_browser", "board_speaker"],
        # 板子没有喇叭这件事，写进能力自述里，界面和排查的人一眼可见。
        "board_speaker": False,
        "note": "板子无喇叭：语音播报默认落在操作电脑浏览器（playback_location=pc_browser），"
                "也可外接 I2S 功放后落到 board_speaker。",
        "errors": {k: {"level": v[0], "message": v[1]} for k, v in VOICE_ERRORS.items()},
    }


def _trace(now, started):
    return {"server_time_ms": now,
            "elapsed_ms": int((time.time() - started) * 1000),
            "version": VERSION}


def _envelope(*, ok, voice_id, timeline, asr, intent, device_mac, answer, tts,
              playback, audio_source, error, trace, **extra):
    out = {
        "ok": ok,
        "voice_id": voice_id,
        "state_timeline": timeline,
        "asr": asr,
        "intent": intent,
        "device_mac": device_mac,
        "answer": answer,
        "tts": tts,
        "playback": playback,
        "audio_source": audio_source,
        "error": error,
        "trace": trace,
    }
    out.update(extra)
    return out

# ============================================================ 板端纯文本信封
# 板端不引 JSON 库——和 command.cpp 的领取应答用纯文本 `request_id|op|k=v` 是同一个
# 理由。这里把同一次语音往返压成若干行 `key=value`：板子只要按行切分、按第一个 '='
# 取值即可，不解析嵌套、不处理转义。字段顺序稳定，以后新增字段一律追加在末尾，
# 老固件读到不认识的键直接忽略，不会因为服务端加了一个字段就整块解析失败。
BOARD_TEXT_PROTO = 1       # 协议版本：板子据此判断"这份应答我认不认识"
BOARD_TEXT_MAX = 400       # 单个值上限，防止一次超长回答把板子的接收缓冲撑爆


def _one_line(value):
    """压成单行、无控制字符的文本，供 key=value 协议安全传输。

    换行会把"一行一个键"直接破坏掉：一句带换行的回答在板子看来就是凭空多出的
    几行，看起来像协议里多了键，而不是"回答里有换行"。所以先把它抹平。
    """
    if value is None:
        return ""
    out = []
    prev_space = False
    for ch in str(value):
        # 控制字符与连续空白一律折成一个空格：不折的话 "a\r\nb" 会变成
        # "a  b"，在板子上就是两个格子，看起来像协议凭空多了一个字段。
        if ch.isspace() or ord(ch) < 0x20:
            if not prev_space:
                out.append(" ")
            prev_space = True
        else:
            out.append(ch)
            prev_space = False
    return "".join(out).strip()[:BOARD_TEXT_MAX]


def _is_ascii(text):
    try:
        (text or "").encode("ascii")
        return True
    except UnicodeEncodeError:
        return False


def _board_text_lines(*, ok, voice, state, intent, heard, conf, answer, tts_url,
                      tts_engine, src, sr, ms, out, verified, err, req, pending):
    """板端 key=value 协议的**唯一定义处**：网页信封和"稍后回来问"都用它。

    字段顺序稳定，以后新增一律追加在末尾——老固件读到不认识的键直接忽略，
    不会因为服务端多了一个字段就整块解析失败。
    """
    return "\n".join([
        "proto=%d" % BOARD_TEXT_PROTO,
        "ok=1" if ok else "ok=0",
        "voice=%s" % (voice if voice is not None else "-"),
        "state=%s" % _one_line(state),
        "intent=%s" % _one_line(intent),
        "heard=%s" % _one_line(heard),
        "heard_len=%d" % len(heard or ""),
        "heard_ascii=%d" % (1 if _is_ascii(heard) else 0),
        "conf=%s" % (("%.2f" % conf) if isinstance(conf, (int, float)) else "-"),
        "answer=%s" % _one_line(answer),
        "answer_len=%d" % len(answer or ""),
        "answer_ascii=%d" % (1 if _is_ascii(answer) else 0),
        "tts=%s" % _one_line(tts_url or "-"),
        "tts_engine=%s" % _one_line(tts_engine or "-"),
        "src=%s" % _one_line(src or "-"),
        "sr=%s" % (sr if sr is not None else "-"),
        "ms=%s" % (ms if ms is not None else "-"),
        "out=%s" % _one_line(out or "-"),
        "verified=1" if verified else "verified=0",
        "err=%s" % _one_line(err or "-"),
        # 下面两个键是第5周"重新采集"两段式握手补的，按规矩追加在末尾：
        #   req      = 本次采集指令的 request_id（没有就是 -）
        #   pending  = 1 表示"指令还在飞，过一会儿再来问"
        "req=%s" % _one_line(req or "-"),
        "pending=%d" % (1 if pending else 0),
    ]) + "\n"


def board_text(result):
    """把 /api/v1/voice/ask 的信封压成板端可解析的纯文本（format=board）。

    为什么多这一层：板子没有 JSON 库，也不该为了显示一句话就引一个。

    同时把"这句话板子能不能如实显示"一并算好（heard_ascii / answer_ascii）：
    板端字体只覆盖 ASCII，遇到中文只能画占位符。与其让板子自己猜，不如服务端
    把事实告诉它，让板子显示 `[zh:28]` 这种诚实的占位，而不是把一句看不懂的话
    当成"显示成功了"——这正是本项目最不能接受的那种失败。
    """
    asr = result.get("asr") or {}
    tts = result.get("tts") or {}
    play = result.get("playback") or {}
    src = result.get("audio_source") or {}
    err = result.get("error") or {}
    timeline = result.get("state_timeline") or []
    state = timeline[-1]["state"] if timeline else "IDLE"
    err_code = err.get("code")
    # 指令还在飞时，时间线最后一项是 FAILED（ok=false 那一刻记的）。直接照抄会把
    # "还在等"显示成"失败"，板子就会去报"重新采集失败"——那是在编造设备的结果。
    # 以 error.code 为准把它改回 RUNNING，pending 一并告诉板子。
    pending = err_code == "device_no_response"
    if pending:
        state = "RUNNING"
    return _board_text_lines(
        ok=bool(result.get("ok")), voice=result.get("voice_id"), state=state,
        intent=result.get("intent") or "-", heard=asr.get("text"),
        conf=asr.get("confidence"), answer=result.get("answer"),
        tts_url=tts.get("audio_url"), tts_engine=tts.get("engine"),
        src=src.get("where"), sr=src.get("sample_rate"), ms=src.get("ms"),
        out=play.get("location"), verified=bool(play.get("verified")),
        err=err_code, req=(result.get("action") or {}).get("request_id"),
        pending=pending)


def _load_timeline(raw):
    try:
        tl = json.loads(raw or "[]")
        return tl if isinstance(tl, list) else []
    except Exception:  # noqa: BLE001
        return []


def _timeline_state(raw):
    tl = _load_timeline(raw)
    return tl[-1]["state"] if tl else "IDLE"


def board_text_of_row(row, *, ok=None, state=None, answer=None, err=None,
                      pending=False, req=None):
    """把已存的 voice_log 行压成板端文本（"稍后回来问"用）。

    不重算 ASR / 意图：那些事实在第一次问答时就定下来了，这里只如实回放，
    免得同一次问答出现两套互相矛盾的说法。
    """
    return _board_text_lines(
        ok=bool(row["ok"]) if ok is None else ok,
        voice=row["id"],
        state=state if state is not None else _timeline_state(row["timeline_json"]),
        intent=row["intent"] or "-", heard=row["asr_text"],
        conf=row["asr_confidence"],
        answer=row["answer"] if answer is None else answer,
        tts_url=("/api/v1/voice/%d/tts" % row["id"]) if row["tts_path"] else None,
        tts_engine=row["tts_engine"], src=row["audio_source"],
        sr=row["sample_rate"], ms=row["audio_ms"],
        out=row["playback_location"], verified=bool(row["playback_verified"]),
        err=(row["error_code"] if err is None else err),
        req=(row["request_id"] if req is None else req), pending=pending)


def resolve_board(conn, voice_id, audio_dir, *, now=None):
    """板子回来取"我那次问答的最终答复"（GET 语义，但会推进一步状态）。

    为什么需要它：板子按了"重新采集一次"，服务端把 capture 指令下发后，
    **必须**让板子回去跑自己的主循环去领取并执行这条指令——如果把板子堵在
    /voice/ask 这次 HTTP 里等结果，它就永远领不到自己的指令，最后被判成
    "设备无响应"。所以握手拆成两半：第一次问拿 request_id + pending，
    板子把指令跑完，再用本函数取最终答复。

    到终态时把最终答复写回**同一条** voice_log（同一次问答只有一条记录、
    一个 voice_id），并补一段对应最终答复的 TTS——第一次问时合的是"还在等"，
    这里合成的才是要播报的那句。
    """
    now = now_ms() if now is None else now
    row = get_voice(conn, voice_id)
    if row is None:
        return None
    rid = row["request_id"]
    if not rid:
        # 查询类：第一次问就已经有答复了，这里只把同一份事实回放一遍。
        return board_text_of_row(row)

    ok, state, answer, data, err = assistant.capture_reply(
        conn, device_mac=row["device_mac"], rid=rid)
    if state == "RUNNING":
        # 还没结果，就不动库里的记录——"还没结果"不是一个结果。
        return board_text_of_row(row, ok=False, state="RUNNING", answer=answer,
                                 err="device_no_response", pending=True, req=rid)

    tts_path = row["tts_path"]
    tts_engine = row["tts_engine"]
    tts_mime = row["tts_mime"]
    tts_bytes = row["tts_bytes"]
    if tts_path is None:
        try:
            syn = synthesize(answer, engine="auto")
            tts_path, _digest = _tts_store(audio_dir, syn["data"])
            tts_engine, tts_mime, tts_bytes = syn["engine"], syn["mime"], len(syn["data"])
        except VoiceError:
            # 合成失败不影响文字答复（与第一次问答同口径），如实留空即可。
            tts_path = None

    tl = _load_timeline(row["timeline_json"])
    if not tl or tl[-1].get("state") != state:
        tl.append({"state": state,
                   "at_ms": max(0, int(now - (row["t_server_recv_ms"] or now)))})
    err_code = (err or {}).get("code")
    conn.execute(
        "UPDATE voice_log SET ok=?, answer=?, error_code=?, tts_engine=?,"
        " tts_ok=?, tts_bytes=?, tts_path=?, tts_mime=?, timeline_json=? WHERE id=?",
        (1 if ok else 0, answer, err_code, tts_engine, 1 if tts_path else 0,
         tts_bytes, tts_path, tts_mime, json.dumps(tl, ensure_ascii=False), voice_id))
    conn.commit()
    return board_text_of_row(get_voice(conn, voice_id), ok=ok, state=state,
                             answer=answer, err=err_code, pending=False, req=rid)

