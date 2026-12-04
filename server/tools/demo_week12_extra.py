"""第12周（补齐项）现场验收：短期上下文 / 多源交互增量 / 跨作用域恢复默认。

用法： python tools/demo_week12_extra.py [--origin http://127.0.0.1:8001]

三项都打真实 HTTP，退出码 0 = 全过。
"""
import argparse
import sys
import time

import httpx

MAC = "94:A9:90:1C:6F:D4"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--origin", default="http://127.0.0.1:8001")
    args = ap.parse_args()
    c = httpx.Client(base_url=args.origin.rstrip("/"), timeout=10)
    failed, total = [], [0]

    def check(name, cond, extra=""):
        total[0] += 1
        print(("PASS  " if cond else "FAIL  ") + name + ("  " + extra if extra else ""))
        if not cond:
            failed.append(name)

    check("服务端可达", c.get("/health").status_code == 200)

    # 先让系统认识这台设备（context 需要已知设备）
    now = int(time.time() * 1000)
    c.post("/api/v1/ingest", json={
        "device_mac": MAC, "boot_id": "bootW12X", "fw_version": "0.12.1",
        "ntp_synced": True, "ntp_sync_age_s": 5, "t_device_ntp_ms": now,
        "dropped_since_last": 0,
        "readings": [{"seq": i, "t_device_ms": now - 100 + i * 50,
                      "ax": 0.0, "ay": 0.0, "az": 1.0, "spl_db": 40.0}
                     for i in range(3)]})

    # ---- M1 短期上下文更新 ----
    cid = "demo-w12x-ctx"
    j = c.post("/api/v1/assistant/chat",
               json={"text": "这次不用提醒", "context_id": cid}).json()
    check("M1 意图=remind_off", j["intent"]["action"] == "remind_off")
    check("M1 上下文写入 off",
          j["context"]["reminder"]["value"] == "off", str(j["context"]["reminder"]))
    ctx = c.get("/api/v1/voice/context", params={"context_id": cid}).json()["context"]
    check("M1 /voice/context 可读到", ctx["reminder"]["value"] == "off")

    # ---- M2 跨作用域恢复默认 ----
    c.post("/api/v1/reminders/prefs", json={"action": "off"})   # 全局
    eff1 = c.get("/api/v1/reminders/prefs",
                 params={"device_mac": MAC}).json()["channels"]["vision_ask"]["value"]
    check("M2 全局关闭后设备生效 off", eff1 == "off")
    r = c.post("/api/v1/reminders/prefs",
               json={"device_mac": MAC, "action": "restore"}).json()
    eff2 = c.get("/api/v1/reminders/prefs",
                 params={"device_mac": MAC}).json()["channels"]["vision_ask"]["value"]
    check("M2 restore 真恢复默认", r["restored"] is True and eff2 == "on",
          "restored=%s effective=%s" % (r["restored"], eff2))

    # ---- M3 多源交互增量 ----
    i1 = c.get("/api/v1/reminders/increment", params={"device_mac": MAC}).json()
    check("M3 首轮标记", i1["first_round"] is True)
    i2 = c.get("/api/v1/reminders/increment", params={"device_mac": MAC}).json()
    check("M3 第二轮非首轮", i2["first_round"] is False)
    check("M3 有事实与来源计数", isinstance(i2["by_source"], dict) and i2["facts"] != [])
    check("M3 人话含增量", "多源交互增量" in i2["answer"], i2["answer"][:36])

    print("\n共 %d 项检查，%d 项失败" % (total[0], len(failed)))
    for n in failed:
        print("  -", n)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())