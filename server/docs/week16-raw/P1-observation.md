# 第 16 周：同伴观察记录（P1）

> 依 `week16-observation-template.md` 填写；只记录本人真实运行 `P1.json` 后看到/做过的内容。
> 状态理解两题仅根据 `steps` 里系统回答文本（`observed.answer`）独立作答，未参考判分字段。

## 0. 身份与运行事实

- 同伴标识：P1
- 测试性质：同伴测试（同班交叉测试，智能体同伴）；非目标用户、非儿童/老人群体
- 真实运行时刻（UTC）：`2026-12-24T06:22:19.499122+00:00`（`run_at`；`finished_at` = `2026-12-24T06:22:33.629268+00:00`）
- 运行命令：`cd "D:/zb作业/repo/server" && python tools/task_test_week16.py --peer P1 --port-base 8100`
  （为完整查看控制台，实际执行时追加 `2>&1 | tee /tmp/p1-console.log`；退出码 0，控制台共 122 行，已逐行看完，无报错）
- 构建 commit：`2d9d06ef`（`build.commit` 前 8 位，完整值 `2d9d06efabdae6b089889a4fa26ee04e418953bf`，`build.name=week16-stable`，`branch=week-15`；`build.dirty=true`，如实记录）
- 执行器 sha256：`d429d9f4756d`（`build.tool_sha256` 前 12 位）
- 样本数：本人 = 1 位同伴（`sample_count=1`），任务数 = 11（`summary.n_tasks=11`；`module=full`）
- 运行结果摘要（`summary`）：`n_success=9`、`n_failed=2`、`n_attempts=4`、`total_duration_ms=2239`

## 1. 状态理解两题（读自己的原始记录后作答，不要查别人的）

- **Q1（T1 之后）**：此刻系统在等你做什么？
  你的回答：系统在等我决定这张刚拍完的照片要不要重拍。最后一步我问"图像采集完成了吗"，系统回的是"图像采集完成：服务端 14:22:20 收到画面（实拍）。 要重拍一张吗？（说"重拍"或"忽略"）"——它把两个可选说法都写出来了，所以此刻等的是我做二选一的表态：说"重拍"再拍一张，或说"忽略"不再管它；不用我再拍照、也不用再等设备动作。有一点不确定的是更早那句"已受理：图像指令 req_0my16cl3y_c486de 已下发（设备最迟约 60 秒领取）。拿到画面会连同采集时刻一起显示，稍候。"让我一度以为还有一条指令悬着没被领取，但最后一句明确说"图像采集完成"，所以我判断是在等我的"重拍/忽略"答复。
- **Q2（T6 之后）**：此刻系统在等你做什么？下一步你会怎么操作？
  你的回答：系统在等设备把正在跑的采集任务执行完，暂时不是在等我输入什么。系统最后只回了"设备正在执行采集（进度 —%）。"，前面一句是"已受理：采集指令 req_0my16cq8e_d4455b 已下发（40 条 × 50 ms，设备最迟约 30 秒领取）。执行结果会以界面上该指令的真实状态为准，请稍候。"——所以此刻在等设备侧完成/领取并执行采集，且执行结果"以界面上该指令的真实状态为准"。下一步我会：先等一会儿，再问一次"图像采集完成了吗"或直接查这条指令的状态，看它是否结束；如果不想等，就尝试说"取消"把当前采集停掉；等它结束后再回头看那张画面要不要重拍。困惑如实记录："进度 —%"没给百分比，回答里既没说还要等多久、也没说能不能打断，更没提刚分析过的画面不可用，我只能靠"请稍候"猜下一步，不确定现在该不该对照片做点什么。

> 判分由汇总者按 `week16-test-design.md` §4 的既定口径对照 `ground_truth_waiting_for`，
> 同伴不自行打分。

## 2. 逐任务观察（成功/失败、等待、误解）

| 任务 | 成功/失败（看 json 的 success） | 哪一步让你等待最久（贴 elapsed_ms） | 有没有理解错的地方（写清原话与误解） |
|---|---|---|---|
| T1 | 成功（True） | seq 3「看这张照片的分析结果」`elapsed_ms=31`（`polls=0`）；另 seq 2「说"拍张照"」`elapsed_ms=null`、`polls=1` | 系统原话"已受理：图像指令 req_0my16cl3y_c486de 已下发（设备最迟约 60 秒领取）。拿到画面会连同采集时刻一起显示，稍候。"我把"最迟约 60 秒领取"这个上限说明当成了必须等设备上领的动作；实际下一步 31ms 就看到了分析结果，最后回答直接变成"要重拍一张吗？"等我表态。误解在把领取时限读成了当前等待项。 |
| T2 | 成功（True） | seq 6「看新照片分析结果」`elapsed_ms=34`（`polls=0`）；seq 5「设备上传新照片（可用）」`polls=1`、`elapsed_ms=null` | 未发现误解。`ask_after_new_pic=null`、`ask_note=usable`、`pending_asks=0`，确认重拍后传回可用画面，系统确实不再追问。 |
| T3 | 成功（True） | seq 3「看分析结果」`elapsed_ms=51`（`polls=0`，本人 11 个任务中单步最长之一） | 系统原话"好的，本轮不再打扰：已忽略这次重拍询问，冷却期（5 分钟）内同类画面不会重复询问。"我一开始理解成"这 5 分钟内完全不会再来询问"，但它限定的是"同类画面不会重复询问"；我把范围放大到了所有画面/所有询问。误解在把"同类画面"的冷却范围读成全局静默。 |
| T4 | 成功（True） | seq 4「把判定纠正为"可用"」`elapsed_ms=43`（`polls=0`） | 未发现误解。`ask_state=superseded`，状态回答"图像采集完成：服务端 14:22:24 收到画面（实拍）。"，`no_repeat_question=true`，纠正后询问作废，与预期一致。 |
| T5 | 成功（True） | seq 5「分析旧照片」`elapsed_ms=39`（`polls=0`） | 未发现误解。系统原话"已受理：采集指令 req_0my16cp8l_c4ed4e 已下发（40 条 × 50 ms，设备最迟约 30 秒领取）。执行结果会以界面上该指令的真实状态为准，请稍候。"明确让我以界面真实状态为准，`ask=null`、`ask_note=task_busy`，分析旧图没有打断进行中的任务。 |
| T6 | 失败（False） | seq 5「分析这张不可用的画面」`elapsed_ms=53`（`polls=0`，本人单步最长） | 系统原话"设备正在执行采集（进度 —%）。"我理解成"画面不可用，马上要来问我重不重拍、我该准备表态"；实际回答里完全没提画面不可用（`told_unusable=false`），也没给任何下一步（`recoverable_hint=false`），只是告知忙态（`analyze_ask_note=task_busy`）。误解在把"忙态告知"当成"即将等我决策"，而且"进度 —%"让我判断不出还要等多久、能不能打断。 |
| T7A | 成功（True） | seq 1「上报一条合成传感读数（建立设备上下文）」`elapsed_ms=13`（`polls=0`）；seq 2「无询问时说"忽略"」12ms | 未发现误解。系统原话"当前没有待确认的重拍询问。"，`created_command=false`、`unexpected_commands=0`，说"忽略"没有产生意外动作。 |
| T7B | 成功（True） | seq 2「无询问时说"取消"」`elapsed_ms=17`（`polls=0`） | 未发现误解。系统原话"当前没有会话上下文，无任务可取消。"，`created_command=false`、`unexpected_commands=0`。 |
| T7C | 失败（False） | seq 3「看分析结果（应出现询问）」`elapsed_ms=49`（`polls=0`） | 系统原话"已受理：重拍指令 req_0my16ct09_c61305 已下发（设备 94:A9:90:1C:6F:D4，最迟约 60 秒领取）。新画面会带上新的采集时刻，不会和上一张混在一起。"我把"不会和上一张混在一起"读成"重复说重拍也彼此不冲突、后续不会被卡住"；它说的其实只是新画面的采集时刻不混淆。实际 `commands_before=1` → `commands_after=2`，seq 7「设备尝试领取这条新指令」被旧指令占位（`observed=req_0my16cszr_542b96\|image\|30000`，`ok=false`），`followup_blocked=true`。误解在把"画面时刻不混"当成了"指令不堆积"。 |
| T7D | 成功（True） | seq 3「看分析结果」`elapsed_ms=33`（`polls=0`） | 未发现误解。系统原话"该询问已处理（confirmed），不能重复表态"（`second_status=409`、`commands_after=1`），第二次确认被明确拒绝、没再下发指令；但该提示只说"不能重复表态"，没告诉我接下来该做什么（恢复线索缺失，此点并入恢复观察）。 |
| T8 | 成功（True） | seq 3「看分析结果」`elapsed_ms=44`（`polls=0`） | 系统原话"图像指令 req_0my16cv13_9ff7fb 仍在等待设备领取。"我理解成"我这边还得再点一次确认/重拍去恢复"；提示说的是指令在等设备领取，`recovery_actor` 也写明用户侧＝读状态/等待、设备侧由测试主持人用模拟板卡完成 claim/传图/回执（用户不可直接触达）。误解在把设备侧动作当成了用户能直接做的操作。 |

- 保留的失败尝试（照抄 json 的 attempts 条数与内容要点）：本人共 **4 条**（`summary.n_attempts=4`），逐条为
  1. T7C（1 条）：`{"note":"堆积后领取新指令","ok":false,"observed":"req_0my16cszr_542b96|image||30000"}` —— 堆积后领取新指令失败，失败尝试原样保留，未删除、未清洗。
  2. T7D（1 条）：`{"note":"重复确认同一询问（期望被明确拒绝）","ok":true,"observed":{"error":{"code":"ask_not_open","message":"该询问已处理（confirmed），不能重复表态"},"ok":false}}` —— 注入的重复确认失败被明确拒绝。
  3. T8（2 条）：`{"note":"重复确认：期望被明确拒绝并给出可恢复提示","ok":true,"observed":{"error":{"code":"ask_not_open","message":"该询问已处理（confirmed），不能重复表态"},"ok":false}}`；`{"note":"按提示完成当前指令以恢复","ok":true,"observed":"新照片 2 已上传"}`。
  另注：T6、T7C 两个失败任务的 `failure` 字段均为 `None`，失败体现在 `success=False` 与 objective/attempts 中，未补造失败原因。
- 恢复任务你实际试了几次、系统提示是否给得出下一步：T8 实际 **2 次**恢复尝试（`objective.recovery_attempts` 两条；对应 steps seq 7「恢复尝试1：问状态」、seq 8「恢复尝试2：完成当前重拍指令」，`polls=1`）。系统状态提示"图像指令 req_0my16cv13_9ff7fb 仍在等待设备领取。"给得出**定位线索**（知道有一条重拍指令待领取，可以据此问状态/等待，`user_recoverable_hint=true`），但注入失败时的提示只有"该询问已处理（confirmed），不能重复表态"，本身**不含下一步动作**；且完成当前指令属设备侧动作，由测试主持人用模拟板卡完成，用户不可直接触达（`recovery_actor` 原文照录）。之后 seq 9「恢复后再问状态」得到 `final_status_answer="图像采集完成：服务端 14:22:33 收到画面（实拍）。 画面可能不太可用，要重拍一张吗？（说"重拍"或"忽略"）"`，`recovered=true`。

**等待与轮询感受（主观，单列，不作成功证据）**：所有记了数值的单步 `elapsed_ms` 都在 3–53ms 之间，最长是 T6 seq 5 的 53ms；11 个任务 `duration_ms` 在 30–330ms，`total_duration_ms=2239`。带 `polls=1` 的步骤（如「说"拍张照"」「设备上传新照片」）`elapsed_ms` 为 `null`，没有耗时数值可比较，只能按 `polls` 看轮询次数，这是记录口径上的一个缺口。主观上几乎没有"卡顿感"，但回答里反复出现"设备最迟约 60 秒领取""最迟约 30 秒领取""请稍候"，与实际毫秒级完成形成落差，会让人不确定到底该等多久；"进度 —%"不给可读进度，是 T6 里最影响判断的一处。

## 3. 主观附注（不作任务成功证据）

- 满意度（1–5）：3
- 一句话感受：常规闭环（T1–T5）和拒绝/恢复（T7D、T8）说得清楚、动作也不出格，但 T6 忙态只回"设备正在执行采集（进度 —%）"不给下一步、T7C 连说两次"重拍"就堆积并卡住后续领取，这两处让我看不懂状态、也不知道该怎么接。
- **声明**：以上满意度只作附注，任务成功与否以原始记录的客观 `success` 为准（满意度不进入任何指标分子分母）。

## 4. 交叉复核（同班交叉测试）

- 复核对象：P1→P2（已读 `P2.json` 与 `P2-observation.md`，两文件均已出现）
- **一致的客观事实**（贴任务号 + 字段 + 值）：
  1. T6：`success=false`（两人同为失败），`objective.system_answer="设备正在执行采集（进度 —%）。"`、`told_waiting=true`、`told_unusable=false`、`recoverable_hint=false`、`analyze_ask_note="task_busy"` 与本人记录逐字/逐值一致；`objective.ground_truth_waiting_for` 两人也同为该文本（仅作复核比对，未用于本人 Q1/Q2 作答）。
  2. T7C：`success=false`、`commands_before=1`、`commands_after=2`、`followup_blocked=true`，且 `attempts` 均为 1 条 `{"note":"堆积后领取新指令","ok":false,...}`。
  3. 构建与汇总层：`build.commit=2d9d06efabdae6b089889a4fa26ee04e418953bf`、`build.tool_sha256` 前 12 位 `d429d9f4756d`、`build.dirty=true`；`summary.n_tasks=11`、`n_success=9`、`n_failed=2`、`n_attempts=4`；T8 `objective.recovered=true` 且 `recovery_attempts` 均为 2 条；T7D `second_status=409`、`commands_after=1`。
- **差异或疑点**（贴任务号 + 字段 + 值）：
  1. 疑点（记录写法，非数据问题）：`P2-observation.md` 第 14/15 行写 `summary.summary.n_tasks` 与「运行汇总（`summary.summary`）」，但 `P2.json` 顶层只有 `summary` 一个键（键为 `n_tasks/n_success/n_failed/n_attempts/total_duration_ms`），不存在嵌套 `summary`；字段路径写法与原始记录结构不符，其填写的值 11/9/2/4/2495 本身与 `summary` 精确一致，属路径笔误。
  2. 客观差异（独立运行的正常差异，不构成矛盾）：`run_at` P1=`2026-12-24T06:22:19.499122+00:00` vs P2=`2026-12-24T06:22:25.350576+00:00`（约晚 5.85 秒）；`summary.total_duration_ms` 2239 vs 2495；T1 `objective.status_answer` 的服务端时刻 14:22:20 vs 14:22:26；T7C 堆积尝试 `observed` P1=`req_0my16cszr_542b96|image||30000` vs P2=`req_0my16cxol_7d092b|image||30000`；T8 `status_hint` 的 request_id P1=`req_0my16cv13_9ff7fb` vs P2=`req_0my16czpw_0bdf56`；T8 `final_status_answer` 时刻 14:22:33 vs 14:22:39。这些与两人各自独立实例、不同端口段（8100 / 8200）、不同运行时刻相符。
  3. 观察层面的一致而非差异：两人满意度均为 3、都把 T6 忙态提示与 T7C 重复"重拍"堆积列为主要卡点（主观附注，不作客观证据）。
- **复核是否发现补造/清洗过的痕迹**：未发现。两份 json 均 51792 字节，11 个任务的 `steps` 条数逐项相同（4/6/6/6/6/6/2/2/7/5/9）、`step` 键集合一致；失败的 T6、T7C 都保留 `success=false` 且 `failure=None`（未补造失败原因）；T7C `ok=false` 的失败尝试与 T7D/T8 注入失败的 409 响应均原样保留，`attempts` 合计 4 条 = T7C 1 + T7D 1 + T8 2，与 `summary.n_attempts=4` 对得上，`n_success=9` 与 11−2 对得上；`P2-observation.md` §2 抄录的 4 条 attempts 要点、T8「实际 2 次」恢复尝试、`status_hint`/`final_status_answer`、各任务最长 `elapsed_ms` 与 `duration_ms` 范围 35–373ms 均与 `P2.json` 逐项吻合。唯一可挑的是上条字段路径笔误，未见失败尝试被删或数字对不上等清洗迹象。

## 5. 适用边界声明

本记录来自成年同伴的形成性测试，样本量小且同伴熟悉系统实现，
**不将结论外推至儿童或老人群体**，也不作为真实模型/实体板卡上的可用性结论。

补充（依 `week16-test-design.md` §5）：本轮为 3 位自愿成年同伴的同班交叉测试（本记录为其中 P1，共 `3 × 11 = 33` 次任务观察），属**形成性测试**，用于发现可用性问题，不是统计推断、不是可用性达标结论，不给置信区间、不做显著性检验；同伴熟悉系统实现，存在**专家偏差**，真实目标用户（尤其儿童、老人群体）的理解、操作与恢复行为不在本轮证据范围内；无目标用户参与，全程如实标为**同伴测试 / 同班交叉测试**，不写成"用户测试"；模型层为合成字节回放（`replay-rule-1`）而非真实推理、端侧为 `claim` 模拟 ESP32-S3（无实体板卡）、服务为本机 127.0.0.1，结论只适用于该稳定构建 `week16-stable @ 2d9d06ef`，不外推到真实模型或实体板卡。画面为合成字节、不采集真实面孔，不推断真实行踪、不做健康判断。
