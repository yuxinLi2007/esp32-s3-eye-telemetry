"""第5周：摄像头抓拍链路 —— 板端抓一张 JPEG 传上来，Web 端按时间看照片。

为什么照片单独一张表、字节单独落盘，而不是塞进 readings：

  - 照片是几百 KB 的二进制。塞进 SQLite 会让每次查曲线都把整张图读进内存
    （画曲线根本不需要画面），还会把库撑大。所以元信息入库，字节落盘，
    库里只记 path，取图时按 id 去磁盘读。
  - 幂等键是 (device_mac, boot_id, image_seq)，与按键事件同一套路：
    板端上传重试撞上自己上一次的成功记录时，返回 200 + 原来那张、不新增。
    否则"网络重传"会变成相册里多出一张一模一样的照片。

延续前几周的口径：
  - 权威时间是 t_server_recv_ms；设备时间只作参考，照旧带
    ntp_synced / ntp_sync_age_s，可信度用 db.trust_level() 现算。
  - 失败必须可见：字节为空、不是 JPEG、写盘失败，一律直接报错，不静默收下。
  - 帧的序号只由板端决定：image_seq 由设备自增，服务端不重新编号，
    这样"第几张"永远是设备说出的事实，重传不会把它改掉。
"""

import hashlib
import os

import db
from commands import BOOT_RE, FW_RE, MAC_RE, CommandError, now_ms

# 一张照片的状态只有"在库里/不在库里"两种，不需要状态机：
# 它没有领取、执行、超时这些过程，收到即成事实。和按键事件不同。

SCHEMA = """
CREATE TABLE IF NOT EXISTS images (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    device_mac       TEXT NOT NULL,
    boot_id          TEXT NOT NULL,
    fw_version       TEXT,
    -- image_seq 在"本次启动"内自增，配合 boot_id 构成幂等键：
    -- 重启后 seq 从 0 重来也没关系，boot_id 变了就是新的一次启动。
    image_seq        INTEGER NOT NULL,
    t_device_ms      INTEGER,          -- 抓图时刻（板上单调时钟，只作参考）
    press_seq        INTEGER,          -- 触发它的按键序号；NULL/0 = 与按键无关
    request_id       TEXT,             -- 非空 = 由某条远程指令触发
    ntp_synced       INTEGER NOT NULL DEFAULT 0,
    ntp_sync_age_s   INTEGER,
    t_device_ntp_ms  INTEGER,
    t_server_recv_ms INTEGER NOT NULL, -- 权威时间：服务端收到的时刻
    n_bytes          INTEGER NOT NULL,
    sha256           TEXT NOT NULL,    -- 内容指纹：同一张图重传/多设备撞车都能认出来
    path             TEXT NOT NULL,    -- 相对 image_dir 的文件名，不存绝对路径
    source_ip        TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_image_seq
    ON images (device_mac, boot_id, image_seq);
CREATE INDEX IF NOT EXISTS idx_images_recv ON images (t_server_recv_ms DESC);
CREATE INDEX IF NOT EXISTS idx_images_rid  ON images (request_id);
"""


def migrate(conn):
    """给已建过的 images 表补后加的列（与 commands/buttons 同一套路）。

    现在还没有要补的列；函数先立在这里，是因为"升级不删库"从第一列开始就要成立。
    """
    return conn


def init_schema(conn):
    conn.executescript(SCHEMA)
    migrate(conn)
    conn.commit()
    return conn


def _validate(*, device_mac, boot_id, fw_version, image_seq):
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
        seq = int(image_seq)
    except (TypeError, ValueError):
        raise CommandError("image_seq 必须是整数，收到 %r" % image_seq, "bad_image_seq")
    if seq < 0:
        raise CommandError("image_seq 不能为负：%r" % image_seq, "bad_image_seq")
    return mac, boot, fw, seq


def store(conn, *, data, image_dir, device_mac, boot_id, image_seq,
          fw_version=None, t_device_ms=None, press_seq=None, request_id=None,
          ntp_synced=False, ntp_sync_age_s=None, t_device_ntp_ms=None,
          source_ip=None, now=None):
    """收下一张照片。返回 (row, deduped)。

    deduped=True 表示 (mac, boot_id, image_seq) 已经存在——板端的重试撞上了
    自己上一次的成功上传。拿回原来那条，不新增："按了几次、拍了几张"这个事实
    只能由板上的序号决定，网络重试不能把它变多。
    """
    now = now_ms() if now is None else now
    mac, boot, fw, seq = _validate(device_mac=device_mac, boot_id=boot_id,
                                   fw_version=fw_version, image_seq=image_seq)
    if not data:
        raise CommandError("图片字节为空", "empty_image")
    # 魔数校验：服务端不接受"随便一段字节"冒充 JPEG。收下非图会污染相册，
    # 而且到前端才炸成裂图，排查时更难定位是谁传的。
    if data[:3] != b"\xff\xd8\xff":
        raise CommandError("不是 JPEG（缺少 FFD8FF 魔数），收到 %d 字节" % len(data),
                           "not_jpeg")

    existing = conn.execute(
        "SELECT * FROM images WHERE device_mac=? AND boot_id=? AND image_seq=?",
        (mac, boot, seq),
    ).fetchone()
    if existing is not None:
        return existing, True

    digest = hashlib.sha256(data).hexdigest()
    image_dir.mkdir(parents=True, exist_ok=True)
    # 内容寻址：同一张图（重传、跨设备撞车）只落一份盘，文件名即指纹。
    name = digest[:24] + ".jpg"
    path = image_dir / name
    if not path.exists():
        tmp = image_dir / (name + ".tmp")
        tmp.write_bytes(data)
        # 原子替换：读侧永远看不到"写了一半"的 JPEG。
        os.replace(tmp, path)

    cur = conn.execute(
        """INSERT INTO images
           (device_mac, boot_id, fw_version, image_seq, t_device_ms, press_seq,
            request_id, ntp_synced, ntp_sync_age_s, t_device_ntp_ms,
            t_server_recv_ms, n_bytes, sha256, path, source_ip)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (mac, boot, fw, seq, t_device_ms, press_seq, request_id,
         1 if ntp_synced else 0, ntp_sync_age_s, t_device_ntp_ms,
         now, len(data), digest, name, source_ip),
    )
    conn.commit()
    return get(conn, cur.lastrowid), False


def get(conn, image_id):
    row = conn.execute("SELECT * FROM images WHERE id=?", (image_id,)).fetchone()
    return row


def list_images(conn, *, limit=24, device_mac=None, request_id=None, now=None):
    where, params = [], []
    if device_mac:
        where.append("device_mac = ?")
        params.append(device_mac.strip().upper())
    if request_id:
        where.append("request_id = ?")
        params.append(request_id)
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    params.append(limit)
    rows = conn.execute(
        "SELECT * FROM images %s ORDER BY t_server_recv_ms DESC, id DESC LIMIT ?"
        % clause, params,
    ).fetchall()
    return [to_dict(r, now) for r in rows]


def to_dict(row, now=None):
    d = dict(row)
    now = now_ms() if now is None else now
    d["ntp_synced"] = bool(d["ntp_synced"])
    d["age_ms"] = now - d["t_server_recv_ms"]
    d["t_trust"] = db.trust_level(d["ntp_synced"], d["ntp_sync_age_s"])
    # url 由服务端给出，前端不必自己拼 id 规则。
    d["url"] = "/api/v1/images/%d" % d["id"]
    return d


def stats(conn, now=None):
    now = now_ms() if now is None else now
    row = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(n_bytes),0) AS bytes,"
        " MAX(t_server_recv_ms) AS last_ms FROM images"
    ).fetchone()
    return {
        "total": row["n"],
        "total_bytes": row["bytes"],
        "last_age_ms": (now - row["last_ms"]) if row["last_ms"] is not None else None,
    }
