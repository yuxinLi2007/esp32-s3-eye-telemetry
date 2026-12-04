"""第13周：连接目标端推理与联网服务 —— 现场验收脚本（对真实本地服务端）。

用法： python tools/demo_week13.py [--origin http://127.0.0.1:8001]

覆盖（对应第13周当堂验证）：
  S1 运行位置清单：/api/v1/capability 里每项功能的 location 与 available 如实列出；
  S2 断网（外部服务全部未配置）后本地推理仍运行：真实图像 → 本地规则引擎产出标签；
  S3 如实标注：结果与答复都带"近端边缘 / 非模型 / 目标设备验收待补"；
  S4 本地推理性能记录：真实耗时落库，读出 p50/p95；
  S5 本地反馈闭环：无外部服务时提醒门/偏好/去重照常工作；

退出码 0 = 全部通过。**本脚本不会把本地规则基线说成端侧模型。**
"""
import argparse
import io
import sys

import httpx
from PIL import Image

BASE = "http://127.0.0.1:8001"
MAC = "94:A9:90:1C:6F:D4"
BOOT = "boot13"


def png(mode):
    im = Image.new("L", (96, 96), 0)
    px = im.load()
    seed = 12345
    for y in range(96):
        for x in range(96):
            if mode == "dark":
                px[x, y] = 8
            elif mode == "gradient":
                px[x, y] = min(255, x * 255 // 95)
            else:
                seed = (1103515245 * seed + 12345) & 0x7FFFFFFF
                px[x, y] = seed % 256
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--origin", default=BASE)
    args = ap.parse_args()
    c = httpx.Client(base_url=args.origin.rstrip("/"), timeout=10.0)
    failed, total = [], [0]

    def check(name, cond, extra=""):
        total[0] += 1
        print(("PASS  " if cond else "FAIL  ") + name + ("  " + extra if extra else ""))
        if not cond:
            failed.append(name)

    check("服务端可达 /health", c.get("/health").status_code == 200)

    # ---- S1 运行位置清单 ----
    cap = c.get("/api/v1/capability").json()
    by = {m["function"]: m for m in cap["manifest"]}
    check("S1 清单含设备端功能", by.get("sensors", {}).get("location") == "device")
    check("S1 清单含服务器功能", by.get("ingest", {}).get("location") == "server")
    check("S1 本地推理标近端边缘", by.get("local_infer", {}).get("location") == "edge")
    check("S1 本地推理目标设备待补",
          by.get("local_infer", {}).get("target_device") == "pending")
    check("S1 外部模型未配置=不可用",
          by.get("vision_model", {}).get("available") is False)
    check("S1 答复声明断网仍可用", "断网后仍可用" in cap["answer"])

    # ---- S2 断网后本地推理仍运行（真实图像）----
    now = int(__import__("time").time() * 1000)
    r = c.post("/api/v1/ingest", json={
        "device_mac": MAC, "boot_id": BOOT, "fw_version": "0.13.0",
        "ntp_synced": True, "ntp_sync_age_s": 5, "t_device_ntp_ms": now,
        "dropped_since_last": 0,
        "readings": [{"seq": i, "t_device_ms": now - 100 + i * 50,
                      "ax": 0.0, "ay": 0.0, "az": 1.0, "spl_db": 40.0}
                     for i in range(3)]})
    check("S2 批次入库", r.status_code == 201)

    labels = {}
    for mode in ("dark", "gradient", "noise"):
        j = c.post("/api/v1/assistant/chat", json={"text": "拍张照"}).json()
        rid = j["command"]["request_id"]
        cl = c.post("/api/v1/commands/claim", content="%s|%s|0.13.0" % (MAC, BOOT))
        if rid not in cl.text:
            cl = c.post("/api/v1/commands/claim", content="%s|%s|0.13.0" % (MAC, BOOT))
        up = c.post("/api/v1/commands/%s/image" % rid, content=png(mode),
                    headers={"X-Device-Mac": MAC, "X-Boot-Id": BOOT,
                             "Content-Type": "image/png"})
        snap = up.json()["snapshot"]
        c.post("/api/v1/commands/%s/result" % rid,
               json={"state": "done", "boot_id": BOOT})
        an = c.post("/api/v1/snapshots/%d/analyze" % snap["id"],
                    json={"task": "usability"}).json()
        inf = an["inference"]
        labels[mode] = inf["label"]
        check("S2 %s 本地推理出结果" % mode, inf["source"] == "local",
              "label=%s score=%s" % (inf["label"], inf["score"]))
        check("S3 %s 标近端边缘" % mode, inf["location"] == "edge")
        check("S3 %s 目标设备待补" % mode, inf["target_device"] == "pending")

    check("S2 暗图判遮挡", labels["dark"] == "occluded")
    check("S2 平滑渐变判模糊", labels["gradient"] == "blurred")
    check("S2 纹理图判可用", labels["noise"] == "usable")

    # ---- S3 人话答复 ----
    ans = c.post("/api/v1/assistant/chat", json={"text": "识别结果"}).json()["answer"]
    check("S3 答复含近端边缘", "近端边缘" in ans)
    check("S3 答复含目标设备待补", "目标设备验收待补" in ans)
    check("S3 答复不冒充真实模型", "真实模型推理" not in ans)

    # ---- S4 性能记录 ----
    perf = c.get("/api/v1/capability").json()["perf"]["local_infer"]
    check("S4 有真实耗时样本", perf["count"] >= 3, str(perf))
    check("S4 p50 可读", perf["p50_ms"] is not None)

    # ---- S5 本地反馈闭环（不依赖外部）----
    off = c.post("/api/v1/reminders/prefs", json={"action": "off"})
    check("S5 本地偏好可写", off.status_code == 200)
    check("S5 生效", c.get("/api/v1/reminders/prefs")
          .json()["channels"]["vision_ask"]["value"] == "off")
    inc = c.get("/api/v1/reminders/increment",
                params={"device_mac": MAC}).json()
    check("S5 多源交互增量可读", "多源交互增量" in inc["answer"], inc["answer"][:40])

    print("\n共 %d 项检查，%d 项失败" % (total[0], len(failed)))
    if failed:
        print("失败项：")
        for n in failed:
            print("  -", n)
        return 1
    print("说明：以上为**近端边缘**验证（本地规则基线，非模型）；"
          "目标设备（板端模型）验收待补。")
    return 0


if __name__ == "__main__":
    sys.exit(main())