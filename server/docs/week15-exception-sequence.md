# 第 15 周联调记录：处理重复、迟到与过期任务

> 本周问题：**网络恢复后旧命令到达，系统会不会再次提醒或执行已经取消的任务？**
>
> 理论 1＋实践 3 学时。讲解事件去重、请求关联、命令有效期和取消结果优先级；
> 对第 1—2 周建立并持续扩展的采集/任务链路注入 重复 / 乱序 / 超时 / 服务不可用。

## 1. 版本冻结（本轮联调基线，改动前已固定）

| 层 | 版本 / 配置 | 说明 |
|---|---|---|
| 服务端 | `app.py`（FastAPI 0.1.0） | 本仓库服务端课主责 |
| 固件 | `FW_VERSION=0.2.0`（`firmware/include/config.h`） | 本轮不改固件行为；端侧课负责"上传重试 / 不重跑"既有口径 |
| 界面 | `index.html` + `commands.js / reminders.js / sources.js / capability.js`（无构建单文件） | 界面课负责"拦截可见"展示；本轮无新增面板 |
| 视觉模型 | 未配置真实模型；联调用 `replay` 回放结论（`occluded`） | 模型课无涉及，回放标注明确非真实推理 |
| 交互规则 | `week15-r1`（本记录）；沿用 `week12-r1` 提醒规则 | 本轮新增入库链路守卫，交互规则不新增 |
| 联调参数 | `COMMAND_TTL_MS=2000`（仅联调进程）、`REMIND_DEDUP_MS=60000` 默认 | 异常序列需确定性短时序，见 §5 |

## 2. 三课联调：共同用例表（确定性异常序列）

执行端：`python tools/demo_week15.py`（自举隔离服务端 + 真实 HTTP，40 项断言全过）。
故障定位均指到**具体环节**（代码路径见 §3），修复分工按三课（服务端 / 端侧 / 界面）。

| # | 用例 | 注入异常 | 期望 | 观测结果 | 故障定位环节 | 负责修复的课 |
|---|---|---|---|---|---|---|
| S1 | 同一意图重复下发 | 重复 | 同 `client_token` 只产生一条指令 | 201 → 200 去重，库中 1 条 | 服务端指令幂等键 `uq_commands_token` | 服务端课 |
| S2 | 取消后旧命令到达 | 迟到 | 撤销后不可领取；迟到回执被拒 | 领取 `none`；done → 409 `already_terminal`；状态保持 `cancelled` | 服务端指令状态机终态守卫 | 服务端课 |
| S3 | 过期任务到达 | 过期 | TTL 过后不可领取、不可执行 | `expired`；领取 `none`；回执 409 | 服务端命令有效期 `sweep()` + 终态守卫 | 服务端课 |
| S4 | 服务不可用 | 不可用 | 上传如实失败，不上演假成功 | 连接被拒，无 2xx | 端侧上传失败如实上报（HTTP 码）；服务端不认未收到的数据 | 端侧课（重试口径）＋服务端课（留痕） |
| S5 | 恢复后补传 | 补传 | 观测仍可作为历史记录 | 重启后同批次 201（非去重），接收时刻为新值 | 服务端接收时刻权威、补传不冒充实时 | 服务端课 |
| S6 | 应答丢失后的重发 | 重复 | 同一批次不重复入库 | 201 + `deduped:true` + `X-Deduped:1`，批次/读数不翻倍 | 服务端批次去重键 `(mac, boot, stream, seq范围)` | 服务端课 |
| S7 | 批内乱序 | 乱序 | 非法批次拒绝并留痕 | 400 `seq_out_of_order`，0 数据落库 | 服务端批内 seq 单调性守卫 | 服务端课 |
| S8 | 跨批相交（应答丢失后盲重传旧段+新段） | 重复/补传 | 旧 seq 不重复、新 seq 不丢，设备能推进缓冲 | 201 + `partial:true`（1 跳过 / 1 新增），seq 恰为 [0,1,2] | 服务端按 seq 增量落库 `seen_seqs()` + `partial_overlap` 留痕 | 服务端课 |
| S9 | 同一画面事件重放 | 重复 | 不重复提醒 | 两次 analyze 同一 ask；`fire_count=1` | 服务端提醒门去重 `dedup_replay`；界面只展示一条横幅 | 服务端课（界面课展示） |
| S10 | 拦截可见性 | 审计 | 任一故障可反查 | `/api/v1/ingest/events` 留痕带中文原因 | 服务端审计表 `ingest_events` | 服务端课（界面课可选展示） |
| S11 | 迟到旧观测补传 | 迟到/乱序 | 不倒退当前状态，旧观测仍留档 | 仍为 `success`，`age_ms≈3s`；库中 2 条（含 1 条 `no_fix`） | 来源事件按**观测时刻**取当前（`sources._last_event`） | 服务端课 |
| S12 | 同一询问重复表态 | 重复 | 只生效一次，不写第二条反馈 | 首次 200；重复 409 `ask_not_open`；反馈 1 条 | 询问终态守卫 `vision.decide_ask` | 服务端课（界面课展示） |
| S13 | 领取后执行超时 | 超时 | 静默→timeout 终态，迟到 done 被拒 | `running(progress=0)` → sweep 结算 `timeout` → done 409 → 状态不复活 | 服务端 `commands.sweep()` + 终态守卫 | 服务端课 |

**共同用例的三个口径（写在代码注释里，不只在本记录里）：**

- **补传的观测仍可作为历史记录**：去重按**已入库的 seq 集合**（`seen_seqs()`）判定，
  只跳过真正重复的 seq，其余一律照常入库——包括相交重传里夹带的新段、以及范围
  相同但内容更全的补传（S8，第二轮联调修复）。来源事件按
  `(device, boot_id, source, t_obs_ms, replay)` 事件级去重，迟到但不同的观测照常入库，
  观测时刻保留原值、接收时刻用服务端真实新值（含批次被去重时，不再沿用首达时刻）。
- **过期控制任务不能继续执行**：`sweep()` 在每次读写时惰性结算，过期/超时/撤销
  立即进入终态，领取接口不可能把终态指令发出去（S2 / S3）。
- **取消结果优先级**：终态不可改。迟到/重放的 done、failed、进度回退、迟到的图
  一律 409 `already_terminal` / `progress_regressed`，界面上刚显示过的终态
  不会凭空变回成功（S2 / S3，延续第 7 周图像终态守卫）。

## 3. 防线实现位置（代码路径）

| 防线 | 位置 |
|---|---|
| 批次去重键 + 唯一索引 | `server/db.py`：`stream_key` 列、`ensure_dedup_index()`、`insert_batch_ex()` |
| 按 seq 增量落库（联调修复） | `server/db.py`：`seen_seqs()`、`accepted_up_to()`；`server/app.py`：`ingest()` |
| 批内乱序守卫 / 相交定位 | `server/db.py`：`find_overlap()`（仅审计定位，不再整批拒绝）；`server/app.py`：`ingest()` |
| 去重/拒绝审计 | `server/db.py`：`record_ingest_event()`；`server/app.py`：`GET /api/v1/ingest/events` |
| 控制链路拒收留痕（联调补齐） | `server/commands.py`：`_reject()`，写 `actor='rejected'` 的同状态注记 |
| 来源事件级去重 | `server/sources.py`：`UNIQUE_EVENT_IDX`、`record()` 幂等 |
| 命令有效期旋钮（联调/运营） | `server/commands.py`：`COMMAND_TTL_MS` 环境变量 |
| 指令幂等 / 终态守卫 / 进度回退 | 既有（第 2/7 周）：`commands.create`、`apply_result`；本轮补显式测试 |
| 提醒事件重放去重 | 既有（第 12 周）：`remind.gate()`；本轮补显式测试 |

## 4. 验收对应当堂验证

| 当堂验证 | 兑现 |
|---|---|
| ① 同一事件重复到达不重复提醒 | S6（批次不重复入库）＋S8（增量落库，旧 seq 跳过）＋S9（提醒 fire_count 只增一次）＋指令 token 幂等（S1）；`pytest test_week15_duplicates.py` 26 项 |
| ② 取消/过期任务不复活 | S2 / S3 / S13；终态守卫 409，状态保持 cancelled / expired / timeout |
| ③ 任一故障能定位到具体环节 | S10：入库链路每个拦截写 `ingest_events`（device_mac / boot_id / seq 范围 / 中文原因）；控制链路的拒收回执另写 `command_events`（`actor='rejected'`，状态不变的注记），两条链路都可反查 |

## 5. 验证记录（本轮实测）

```bash
cd server
python -m pytest -q                                  # 297 passed（基线 271 + 本轮 26，无回归）
python -m pytest test_week15_duplicates.py -q        # 26 passed
python tools/demo_week15.py                          # 40/40 PASS，退出码 0（S0–S13，含服务不可用→恢复）
for f in static/*.js; do node --check "$f"; done     # 静态脚本语法检查全部通过
node tools/ui_check.mjs                              # 界面脚本回归（需 8000 端口服务）
```

**ui_check 的覆盖边界（如实说明）**：`tools/ui_check.mjs` 只加载内联脚本与
`commands.js`，**不加载 `sources.js` / `reminders.js`**。所以本轮对这两个文件的
改动不能拿"ui_check 无变化"当证据，实际靠 `node --check static/*.js` 语法检查、
`/health` 与手工核对页面；已把 `node --check static/*.js` 与 `pytest` 加进
提交前检查（本机已执行）。CI 侧的合入因推送凭据权限受阻，见 §9.5。

## 6. 剩余问题与补验安排

| 剩余问题 | 状态 | 补验安排 |
|---|---|---|
| 第 14 周（断网/恢复的"待发送/已接收/失败"四态与受控重试）尚未实现 | 未完成 | 待补：端侧缓存与重试队列；第 15 周的批次去重恰好是它的"服务端一半"（重发不重复入库），串起来即完成 |
| 固件无本地重发缓冲：断电即丢未上传样本 | 未完成（既有遗留） | 待第 14 周端侧课补；本轮仅在服务端验证"重发不重复" |
| 指令 `RUNNING` 无绝对超时上限（deadline 只看最后动静） | 既有遗留 | 服务端课补绝对上限兜底（独立于本周去重） |
| 界面无专门的"去重/拒收"展示 | 部分（`ingest_events` 已可查） | 界面课可选：状态页加一行"最近拦截 N 次 + 原因"，非必做 |
| 跨进程并发双投 | 兜底已就位（唯一索引 + 冲突读回） | 补并发压测（当前单进程 uvicorn 足够本平台规模） |
| `X-Deduped` 只对 ingest 返回（固件按 201 判定成功，200 会被误报为失败） | 已规避 | 固件升级到识别 `deduped` 标志时，可改为 200 + 语义，属可选优化 |
| 端侧缓冲推进只认 201，未按应答里的 `accepted_up_to` 精确推进 | 服务端侧已修：纯重复与增量补录恒返回 201，固件不会再因 409 卡死 | **待补验**：第 14 周端侧课让固件读取 `accepted_up_to` 精确 `ring_drop_front`，并重跑盲重传序列；本轮只在假板子 / 本机真实 HTTP 上验证服务端一半，未上真机 |
| 来源事件去重键原不含 `boot_id`（uptime 计时下跨重启误去重） | 已修（`uq_source_events_v2`） | 已在单测中固定"跨 boot 同刻观测是两条不同观测"；真机若确认 `t_obs_ms` 为绝对 NTP 时间，可再评估是否放宽 |

## 7. 迁移项（个人模块能否承受重复输入和迟到响应）

- 检查结果（第二轮联调修复后）：采集链路（ingest）、任务链路（commands）、
  提醒链路（remind）、多源状态（sources）四类个人模块**均能承受重复输入与迟到响应**——
  重复输入要么幂等（批次/事件/token 去重），要么按 seq 增量落库（相交重传只补新段、
  旧段跳过并留痕 `partial_overlap`），要么被明确拒绝并留痕（批内乱序 400、终态 409）；
  迟到响应要么按历史落库（补传观测、不倒退当前状态），要么被终态守卫拒收
  （取消/过期/超时后回执，且拒收本身写 `command_events` 可反查）。
- 迁移规则（第 14 周 → 第 15 周，互为表里）：观测数据"可补传、按原观测时间解释"由
  第 10/14 周口径覆盖（`sources.t_obs_ms` / 批次保留原 seq 与 t_device_ms）；
  控制命令"过期不执行、迟回执不复活"由第 2 周状态机 + 本轮守卫覆盖。
  任何"断网恢复后旧消息到达"型需求，用同一套三件套：**幂等键（去重）+ 有效期（TTL/终态）+
  审计留痕（可定位）**。

## 8. 备用路径：外部接口阻塞与责任记录

本周的必修路径（去重 / 乱序 / 过期 / 不可用）全部在**本仓可控范围内**完成，
不依赖任何外部服务。以下外部依赖未通，按课程要求如实记录责任，并说明
在参考服务/共享设备上如何完成本课对应能力验证——**不以"等外部通了再说"结课**。

| 外部依赖 | 当前状态 | 阻塞原因 | 责任方 | 本课对应能力如何验证 |
|---|---|---|---|---|
| 真实视觉模型（`VISION_BASE_URL` / `VISION_API_KEY` / `VISION_MODEL`） | 未配置 | 无密钥与可达端点 | 模型课（提供基线）/ 服务端课（接入） | 用 `VISION_REPLAY_*` 回放结论（`occluded`）走完 analyze → 询问 → 反馈全链路；**去重/终态守卫与模型真假无关**，故本课能力可完整验证（S9/S12）。回放结论在界面与答复中明确标注"非真实推理" |
| LLM 意图解析（`LLM_API_KEY` / `LLM_MODEL`） | 未配置 | 无密钥 | 服务端课 | 自动降级到规则解析，`/health` 与答复均不冒充在线（既有第 11/13 周口径） |
| 语音 ASR/TTS（`VOICE_ASR_URL` 等） | 未配置 | 无服务地址 | 服务端课 | 界面逐项显示"不可用"，不假装在线（`capability.js`） |
| ESP32-S3 真机（固件 0.2.0） | 未接入本轮联调 | 共享设备排队 | 端侧课 | 用 `command_sim.py` / `demo_week15.py` 扮演假板子打**真实 HTTP**，制造重复领取、迟到回执、静默超时；端侧"重试不重跑"口径由其负责，本轮只验证服务端一半 |
| 试运行平台（`http://123.58.43.162/groups/liyuxin/`） | **401 需鉴权** | 平台入口要求管理员发放的组账号/密码，本轮未持有 | 平台管理员 / 部署方 | 本机以 `127.0.0.1:8000` 完成全部 40 项真实 HTTP 断言；平台 401 属**入口鉴权**而非服务故障，不据此判定联调失败，也不把"能打开页面"当作"联调已通过"的证据 |

**责任边界（一句话）**：本周所有"不重复、不复活、可定位"的结论都产自
**本机真实 HTTP**（隔离实例 + 隔离库），不借任何外部服务背书；外部接口一旦打通，
只需替换端点配置重跑 `demo_week15.py`，断言集合不变。这也是把"回放"和"真机"
分开标注的原因——通不了就明说通不了，能力验证走参考路径。

## 9. 第二轮：审核复核与必修项修复记录

按课程要求请**另一个智能体作为审核老师**复核，结论为「有条件合格」，列出
4 项必修与 6 项建议。逐条处理结果如下（审核全程只读，未改动仓库）。

### 9.1 必修项

| 必修项 | 处理 |
|---|---|
| P0-1 相交重传整批 409 导致新样本永久丢失 + 固件缓冲卡死 | **已修**：`seen_seqs()` 按已入库 seq 集合判定，只落库新段；恒返回 201 + `partial` / `n_skipped` / `n_accepted` / `accepted_up_to`，固件按 201 推进缓冲即自愈。无需改固件。回归用例 `test_blind_retransmit_never_loses_new_samples`（首传 0..4 → 重发 2..6 / 4..8 / 6..10，最终 seq 0..10 无缺口），demo S8 |
| P0-2 去重键只看 min/max，内容不同的补传被吞 | **已修**：同一套按 seq 增量落库同时解决。回归用例 `test_same_range_different_content_is_not_deduped`（先 `[0,1,5]` 再 `0..5`，最终 0..5 完整）；`find_overlap()` 保留但降级为审计定位，不再整批拒绝 |
| P1-3 文档 `15 项` 与实测不符、ui_check 被当作无效证据 | **已修**：§4 改为真实的 26 项，§5 如实写明 `ui_check.mjs` 不加载 `sources.js`/`reminders.js`；`node --check static/*.js` 与 `pytest` 已作为本机提交前检查执行，CI 合入受阻见 §9.5 |
| P1-4 "sources.js 括号语法错误已修复"在仓库中查无实据 | **已澄清**：见 9.3 |

### 9.2 建议项（已完成）

| 建议项 | 处理 |
|---|---|
| P2-5 缺真正的"执行超时"端到端注入 | demo 新增 **S13**：`claim → running(progress=0) → sweep(now=deadline+1) → timeout → 迟到 done 409`，确定性、用生产同一个 `sweep()`，不 sleep 撞时序 |
| P2-6 去重分支来源事件沿用首达接收时刻 | `app.ingest` 去重分支改用现场 `recv_ms` |
| P2-7 控制链路拒收无留痕 | `commands._reject()` 写 `actor='rejected'` 的**同状态注记**（状态不变），覆盖 `already_terminal` / `boot_mismatch` / `mac_mismatch` / `not_claimed` / `progress_regressed`；新增断言用例 |
| P2-8 / P2-9 两条弱断言 | 新增"真实先到、回放后到"（守 `replay ASC`）与"过期后不经任何读接口直接 `claim()`"（守 `claim` 内的 `sweep()`）两条用例；**均经变异测试验证**：去掉 `replay ASC` / 注释掉 `claim` 的 `sweep()` 各自让对应用例失败 |
| P3-10 `uq_source_events` 不含 `boot_id` | 换成 `uq_source_events_v2(device_mac, boot_id, source, t_obs_ms, replay)`，先 `DROP` 旧索引再建，避免旧约束继续误伤；新增跨 boot 同刻观测用例 |
| CI 只跑 ui_check | **部分完成**：本机已按 `node --check static/*.js` + `pytest -q` 执行验收；`week-progress.yml` 的改动因推送凭据无 `workflow` scope 被 GitHub 拒绝，见 §9.5 的责任与补验安排 |

### 9.3 关于「缺陷 B」的证据边界（如实更正）

审核老师指出：`66bb924` 的 diff 只有 `API_ROOT` / `api()` 的添加与 `fetch` 包装，
**没有任何"补括号"的改动**；把 `66bb924^`、`ae77b9a`、`8184257`、`cdddbaa`、
`99539f2` 及全部历史版本的静态脚本逐个 `node --check`，**全部通过**。

核对后确认审核老师是对的，且原因是：**那个括号不匹配存在于"部署子路径适配"的
未提交工作区文件里，从未进入任何 commit**。父提交 `8184257` 的 `sources.js`
还没有 `api()` 包装，因此不含该错误；我把括号修好之后才连同部署适配一起提交进
`66bb924`，所以 diff 里表现为"新增的 fetch 包装行"，看不出补括号。

⇒ 因此**不能声称"仓库历史里存在一个含该语法错误的提交"**，也不应把 `66bb924`
的 diff 当作该缺陷的证据。准确表述是：工作区自查发现并修正，仓库历史无此错误的
痕迹；为防止同类静默失效复发，已把 `node --check static/*.js` 作为提交前检查执行，
CI 侧的合入受阻见 §9.5。
这条更正已同步到 PR #17 描述与开发日志。

### 9.4 修复后实测

```
python -m pytest -q                            → 297 passed（基线 271，无回归）
python -m pytest test_week15_duplicates.py -q   → 26 passed
python tools/demo_week15.py                     → 40/40 PASS，退出码 0
node --check static/*.js                        → 全部通过
```

**仍待补验**（已列入 §6）：固件按 `accepted_up_to` 精确推进缓冲的真机测试、
第 14 周端侧重试队列、并发双投压测。

### 9.5 唯一未落地项：CI 门槛改动被凭据权限阻塞

建议项「CI 加 `node --check static/*.js` 与 `pytest`」的 workflow 改动已写好，
但推送时 GitHub 返回：

```
refusing to allow an OAuth App to create or update workflow
`.github/workflows/week-progress.yml` without `workflow` scope
```

按课程"**对外部接口阻塞记录责任，并在参考服务/共享设备完成本课对应能力验证**"
的口径如实记录：

| 项 | 内容 |
|---|---|
| 阻塞对象 | `.github/workflows/week-progress.yml`（开 PR 门槛加语法检查 + pytest） |
| 阻塞原因 | 本轮使用的凭据是无 `workflow` scope 的 OAuth App，GitHub 禁止其更新 workflow 文件 |
| 责任方 | 凭据发放方 / 仓库管理员（需提供带 `workflow` scope 的凭据或代合入该改动） |
| 参考路径验证 | 本课能力**不依赖 CI**：同一套命令已在本机作为提交前检查完整执行并全过（§9.4）；`demo_week15.py` 自举隔离服务端 + 真实 HTTP 亦不依赖 CI |
| 补验安排 | 换用带 `workflow` scope 的凭据后合入 workflow 改动，重跑一次流水线确认门槛生效 |

因此本轮提交**不含** workflow 文件改动；文档中所有"CI 已生效"的表述均已改为
"本机提交前检查已执行，CI 合入受阻"。