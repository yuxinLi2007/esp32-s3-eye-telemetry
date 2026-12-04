"""第13周：本地（近端边缘）图像可用性推理基线 —— 纯本地、离线、无外部服务。

**这不是机器学习模型。** 它是一个确定性的图像统计规则基线（亮度/对比度/边缘能量），
明确标注 `engine=local_rule`、`source=local`，不得被当作"端侧模型推理"的证据。

它存在的意义（对应第13周当堂验证）：
  1. 关闭外网 / 外部视觉服务未配置时，系统仍有一条**真实可运行**的本地推理与反馈路径；
  2. 运行位置如实标为 `edge`（近端边缘 = 本机/近端主机），目标设备验收标 `pending`；
  3. 每次推理都记一条真实耗时（infer_perf 表），供"目标端性能记录"对照，
     不用猜测值充数。

与 vision.py 的关系：vision 负责路由（external → local → replay）与结构化结果解析，
本模块只负责"本地算一遍并如实标注来源"，不冒充实拍模型输出。
"""

import io
import time

try:  # Pillow 缺失时本引擎不可用（如实降级到 replay，而不是假装能跑）
    from PIL import Image

    _PIL_OK = True
except Exception:  # pragma: no cover - 环境相关
    Image = None
    _PIL_OK = False

ENGINE = "local_rule"
MODEL_VERSION = "local-rule-v1"
LOCATION = "edge"          # 近端边缘（本机），不是板端
TARGET_DEVICE = "pending"  # 目标设备（板端）验收待补

# 规则阈值（全部为可解释的统计量，不含学习参数）
SIZE = 64
DARK_MEAN = 22.0           # 平均亮度低于此值 → 画面过暗/遮挡
FLAT_STD = 6.0             # 灰度标准差低于此值 → 几乎没有内容
BLUR_EDGE = 6.0            # 相邻像素平均梯度低于此值 → 模糊
OVEREXPOSED_MEAN = 246.0   # 过曝且平坦 → 遮挡


class LocalInferUnavailable(Exception):
    """Pillow 不可用时抛出；调用方据此降级到 replay，并如实说明原因。"""


def now_ms():
    return int(time.time() * 1000)


def available():
    return _PIL_OK


def ensure_schema(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS infer_perf (
             id            INTEGER PRIMARY KEY AUTOINCREMENT,
             engine        TEXT NOT NULL,
             model_version TEXT NOT NULL,
             label         TEXT,
             latency_ms    INTEGER NOT NULL,
             n_bytes       INTEGER NOT NULL,
             t_server_ms   INTEGER NOT NULL)"""
    )
    conn.commit()


def _metrics(data):
    """把图像缩到 64×64 灰度，算三个可解释统计量。纯本地、无网络。"""
    try:
        im = Image.open(io.BytesIO(data))
        im = im.convert("L").resize((SIZE, SIZE))
        px = list(im.tobytes())
    except Exception as exc:
        # 截断/伪造字节不是"画面"，不猜标签：如实报告无法解码
        raise LocalInferUnavailable("图像无法解码：%s" % exc.__class__.__name__)
    n = len(px)
    mean = sum(px) / n
    var = sum((p - mean) ** 2 for p in px) / n
    std = var ** 0.5

    total, count = 0, 0
    for y in range(SIZE):
        row = y * SIZE
        for x in range(SIZE - 1):
            total += abs(px[row + x] - px[row + x + 1])
            count += 1
        if y < SIZE - 1:
            nxt = (y + 1) * SIZE
            for x in range(SIZE):
                total += abs(px[row + x] - px[nxt + x])
                count += 1
    edge = total / count if count else 0.0
    return {"mean": mean, "std": std, "edge": edge}


def classify(data, task="usability", conn=None, now=None):
    """本地规则推理。返回与外部模型同构的结构化结果 + 运行位置标注。

    score 是规则置信度（未校准），不是现实正确率——与第8周口径一致。
    """
    if not _PIL_OK:
        raise LocalInferUnavailable("Pillow 未安装，本地规则引擎不可用")
    if not data:
        raise ValueError("empty image")
    now = now_ms() if now is None else now
    t0 = time.perf_counter()
    m = _metrics(data)

    if m["mean"] < DARK_MEAN:
        label = "occluded"
        score = min(0.97, 0.55 + (DARK_MEAN - m["mean"]) / DARK_MEAN * 0.42)
        reason = "平均亮度 %.1f 低于 %.0f" % (m["mean"], DARK_MEAN)
    elif m["mean"] > OVEREXPOSED_MEAN and m["std"] < FLAT_STD:
        label = "occluded"
        score = 0.9
        reason = "过曝且平坦（mean=%.1f std=%.1f）" % (m["mean"], m["std"])
    elif m["std"] < FLAT_STD:
        label = "occluded"
        score = min(0.97, 0.6 + (FLAT_STD - m["std"]) / FLAT_STD * 0.35)
        reason = "灰度标准差 %.2f 低于 %.1f（几乎没有内容）" % (m["std"], FLAT_STD)
    elif m["edge"] < BLUR_EDGE:
        label = "blurred"
        score = min(0.95, 0.55 + (BLUR_EDGE - m["edge"]) / BLUR_EDGE * 0.35)
        reason = "边缘能量 %.2f 低于 %.1f（画面模糊）" % (m["edge"], BLUR_EDGE)
    else:
        label = "usable"
        score = min(0.95, 0.55 + m["edge"] / 160.0)
        reason = "边缘能量 %.2f、标准差 %.1f 正常" % (m["edge"], m["std"])

    latency = int((time.perf_counter() - t0) * 1000)
    if conn is not None:
        ensure_schema(conn)
        conn.execute(
            "INSERT INTO infer_perf (engine, model_version, label, latency_ms,"
            " n_bytes, t_server_ms) VALUES (?,?,?,?,?,?)",
            (ENGINE, MODEL_VERSION, label, latency, len(data), now))
        conn.commit()

    return {
        "task": task,
        "label": label,
        "score": round(max(0.05, min(0.99, score)), 2),
        "rejected": False,
        "model_version": MODEL_VERSION,
        "engine": ENGINE,
        "source": "local",
        "location": LOCATION,
        "target_device": TARGET_DEVICE,
        "latency_ms": latency,
        "detail": reason,
        "metrics": {k: round(v, 2) for k, v in m.items()},
    }


def perf(conn, limit=200):
    """本地推理的真实耗时记录（供"目标端性能记录"对照）。"""
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT latency_ms FROM infer_perf WHERE engine=?"
        " ORDER BY id DESC LIMIT ?", (ENGINE, limit)).fetchall()
    vals = sorted(r["latency_ms"] for r in rows)
    if not vals:
        return {"count": 0, "p50_ms": None, "p95_ms": None, "max_ms": None}

    def _pct(p):
        idx = min(len(vals) - 1, int(round((len(vals) - 1) * p)))
        return vals[idx]

    return {"count": len(vals), "p50_ms": _pct(0.50),
            "p95_ms": _pct(0.95), "max_ms": vals[-1]}