# 第 17 周：个人项目迁移方案

> 本周问题：本学期借助智能体自行开发的交互系统中，哪些模块能用于个人项目，
> 自己能否解释并修改？

## 迁移模块选定：按键→物理反馈闭环（第 3 周）

**选这个模块的理由**：
1. 它是一个**独立闭环**：按键 → LED 本地反馈 → 上报 → 回应 → LED 远程反馈，
   不依赖连续采集流、不依赖图像模型、不依赖语音服务。
2. 代码量小（固件 ~180 行 + 服务端 ~120 行 + 前端 ~110 行），可以完整解释。
3. 对应 PocketPilot 的核心交互模型：物理设备触达 → Android BLE 命令 → 执行结果反馈。

## 模块输入/状态/输出/失败处理

| 层次 | 输入 | 内部状态 | 输出 | 失败处理 |
|------|------|----------|------|----------|
| **固件（button.cpp）** | GPIO 引脚电平（消抖 30ms） | `g_queue`(8条)、`g_dropped`(丢弃计数)、`g_press_seq`(序号) | LED 图案(闪1/闪2/闪6)+HTTP POST | 1. 离线→本地LED仍闪 2. 上传失败→排队重试(最多5次) 3. 队列满→丢弃+计数，下次上传带出 |
| **服务端（buttons.py）** | POST /api/v1/button（幂等键：device_mac+boot_id+press_seq） | button_events 表(state/received→acked/cancelled) | 200/201+JSON; respond→创建 notify 指令 | 1. 重复上报→幂等返回原记录 2. 未配置 token→401 |
| **前端（button.js）** | GET /api/v1/button（2s 轮询） | events[] 缓存、busyId(防抖) | DOM 行渲染+回应/取消按钮 | 1. 401→弹窗输 token 2. 网络失败→静默，下轮重试 |
| **指令通道（commands.py）** | commands.create(op=notify) | commands/command_events 表 | 设备领取→执行→done/failed | 1. 设备离线→expired 2. 执行超时→timeout |

## 迁移到 PocketPilot 的映射

| 音效 telemetry 模块 | → | PocketPilot Android 模块 |
|---------------------|---|--------------------------|
| `button.cpp`（GPIO 消抖、LED 图案） | → | `GattWriteChunker.java`（BLE write 分片）+ 通知接收 |
| `buttons.py`（事件幂等、回应→notify 指令） | → | `PocketProtocol.java`（命令编解码）+ `CommandValidator.java` |
| `button.js`（轮询渲染、ack/cancel 按钮） | → | Android Activity 中的 RecyclerView + 通知监听 |
| `commands.py`（状态机 pending→claimed→running→done/failed） | → | `ExecutionStatus.java` 枚举 + `CommandResult.java` |
| `remind.py`（去重、冷却、偏好回退） | → | `FinancialGuard.java`（开销守卫）+ `ActionPolicy.java`（策略） |

## 独立验证：按键模块可单独提取运行

```bash
# 提取按键模块的所有文件：
#   firmware/src/button.cpp, button.h
#   firmware/include/config.h（GPIO/LED 引脚定义）
#   server/buttons.py
#   server/static/button.js
#   server/test_buttons.py

# 独立测试（仅按键模块）：
cd server && python -m pytest test_buttons.py -v
# 预期：5 passed（幂等、统计、回应/ack、回应/cancel、notify 指令下发）
```

## 一处小修改（证明个人能独立修改）

**修改**：在 `button.cpp` 的 `led_start()` 调用的第一个参数（按下闪持续时长）从 `120ms` 改为 `180ms`，使 LED 闪更明显。

```diff
-#define PRESS_ON_MS    120
+#define PRESS_ON_MS    180  // 延长按下闪以适配环境光
```

**修改前后对照**：修改前按下反馈 120ms（眼角余光可能错过），修改后 180ms（更易感知）。不影响其他功能。
执行 `test_buttons.py` 后仍 5 passed — 固件常量变更不影响服务端接口测试。

## 迁移总结

- ✅ 能解释模块的输入（GPIO）、状态（队列+序号）、输出（LED+HTTP）、失败处理（离线不丢弃确认）
- ✅ 独立完成一处小修改（PRESS_ON_MS 常量值变更）
- ✅ 修改后核心测试全部通过
- ✅ 对应 PocketPilot 的 Android BLE 交互模型清晰可移植