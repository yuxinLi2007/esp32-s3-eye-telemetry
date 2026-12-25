# 第 16 周：P4 → P3 同班交叉复核（补 P2→P3 主观复核缺口）

## 0. 身份与真实复核时刻

- 复核者：**P4，同班智能体同伴**（按 `prompts/week-16.md` 备用路径"同班交叉测试"的同伴身份参与复核）；非目标用户、非儿童/老人群体。
- 复核对象：`week16-raw/P3.json` 与 `P3-observation.md`；对照 `P2.json` / `P2-observation.md`、`P1.json` / `P1-observation.md`，口径依据 `week16-test-design.md`，缺口来源 `week16-analysis.md` §8 与 §10 剩余问题 5。
- **真实复核时刻**（本次会话用系统 `date` 取得，未编造）：开始取到 `2026-12-25 09:00:45`（`%z=+0800`）/ UTC `2026-12-25T01:00:45Z`；成文前取到 `2026-12-25 09:03:15`（`+0800`）/ UTC `2026-12-25T01:03:15Z`。P1/P2/P3 的运行时刻是 2026-12-24 UTC，本复核发生在其次日，不与任何运行时刻混淆。
- 任务依据：`week16-analysis.md` §8 记「P2 → P3 ❌ 未完成；P2 会话在补写 §4 前被网络 502 中断，`P2-observation.md` §4 保留"待补写"原样」；§10 列「P2→P3 主观交叉复核缺口 → 补一次同班交叉复核（不补造）」。`prompts/week-16.md` 备用路径要求「同班交叉测试；**不得补造参与者或数据**」，且「同伴身份与运行时刻如实留档」。

## 1. 复核范围与方法

读取的全部文件：`prompts/week-16.md`、`server/docs/week16-analysis.md`、`server/docs/week16-test-design.md`、`week16-raw/P3.json`、`P3-observation.md`、`P2.json`、`P2-observation.md`、`P1.json`、`P1-observation.md`。

方法：**只读核对**。用 `python -c` 解析三份 json（不写回），逐字段比对任务级 `success` / `failure` / `objective` / `attempts` / `steps` / `summary` / `build`，再把观察记录自述与 json 对照；另用 `sha256sum` 实算当前执行器文件哈希、用 `git status --short` 检查工作区。未运行执行器、未生成新的 `<peer>.json` 或观察记录、未修改/删除任何已有文件、未提交或推送 git。核对维度即本次委派要求的 7 项：任务数/成功失败/`summary`、T6/T7C 关键字段、失败 `attempts`、`build.commit`/`tool_sha256`、Q1/Q2 与客观字段（专家偏差）、补造痕迹、P2 §4 待补写痕迹。

## 2. 逐项核对结果

### 2.1 任务数 / 成功失败 / `summary`

- `P3.json` 顶层键：`peer / module / run_at / test_type / build / sample_count / tasks / finished_at / summary`；`peer=P3`、`module=full`、`sample_count=1`、`test_type=同伴测试（同班交叉测试，智能体同伴）；非目标用户、非儿童/老人群体`。
- `summary = {n_tasks: 11, n_success: 9, n_failed: 2, n_attempts: 4, total_duration_ms: 2457}`。
- 11 个任务 `id` 依次 T1/T2/T3/T4/T5/T6/T7A/T7B/T7C/T7D/T8；`success` 依次 True、True、True、True、True、**False(T6)**、True、True、**False(T7C)**、True、True ⇒ 9 成功 / 2 失败 = 11，与 `n_success=9`、`n_failed=2` 相符；两个失败任务的 `failure` 均为 `None`。
- `P3-observation.md` §0 自述「本人 = 1 位同伴，任务数 = 11（`summary.n_tasks`；`module=full`）」，§2 表格 11 行成功/失败、§3 满意度 3，与 json 无出入。§2 表格各任务的「最长 `elapsed_ms` / `duration_ms` / `polls` 合计」逐项与 json 的 `steps` 吻合：T1 32/149/1、T2 61/339/2、T3 49/378/2、T4 59/252/1、T5 50/253/1、T6 48/229/1、T7A 13/21/0、T7B 17/38/0、T7C 35/280/1、T7D 38/226/1、T8 41/292/2。
- 三份 json 对照：`summary` 除 `total_duration_ms`（P1 2239 / P2 2495 / P3 2457）外完全相同；11 个任务的 `steps` 条数逐项相同（4/6/6/6/6/6/2/2/7/5/9）；文件字节数 P1=51792、P2=51792、P3=51790，与 `week16-analysis.md` §8 的记载一致。

### 2.2 失败任务 T6 / T7C 的 `objective` 关键字段（逐值）

先说明字段分工：`objective` 内**不含** `success`（`success` 是任务级键）；T6 是状态探针（`state_probe=true`）含 `told_*` / `recoverable_hint`，T7C 是误触发探针含 `commands_*` / `followup_blocked`，因此七个指定字段在两任务上按探针类型分布，不是每个任务都齐备。

| 字段 | P3 T6 | P1/P2 T6 | P3 T7C | P1/P2 T7C |
|---|---|---|---|---|
| `told_waiting` | `true` | 均 `true` | 无此键 | 无此键 |
| `told_unusable` | `false` | 均 `false` | 无此键 | 无此键 |
| `recoverable_hint` | `false` | 均 `false` | 无此键 | 无此键 |
| `commands_before` | 无此键 | 无此键 | `1` | 均 `1` |
| `commands_after` | 无此键 | 无此键 | `2` | 均 `2` |
| `followup_blocked` | 无此键 | 无此键 | `true` | 均 `true` |
| `success`（任务级） | `false` | 均 `false` | `false` | 均 `false` |

另：三份 T6 `objective.system_answer` 逐字同为「设备正在执行采集（进度 —%）。」、`analyze_ask_note` 同为 `task_busy`、`ground_truth_waiting_for` 同为「设备正在执行采集；画面不可用但因设备忙暂不询问，需等当前任务结束（或取消它）后再重拍/再看状态」；T7C `probe` 同为「已有未终结指令时重复说重拍」，`answer` 三份仅 request_id 不同（P3 `req_0my16cwkq_57c1d9`、P1 `req_0my16ct09_c61305`、P2 `req_0my16cxp5_781b69`），符合独立隔离实例。**逐值一致，无一处不符**；`P3-observation.md` §4 对 P1 的同名值比对结论也成立。

### 2.3 失败 `attempts` 是否原样保留

- P3 共 4 条：T7C 1 条 `{"note":"堆积后领取新指令","ok":false,"observed":"req_0my16cwk7_ecbee1|image||30000"}`；T7D 1 条 `ok=true`、`observed` 为 409 `ask_not_open`「该询问已处理（confirmed），不能重复表态」；T8 2 条（注入失败 409 + `{"note":"按提示完成当前指令以恢复","ok":true,"observed":"新照片 2 已上传"}`）。合计 4 = `summary.n_attempts=4`，唯一 `ok=false` 的失败尝试仍在，未被删除或改写；两失败任务 `failure=None`，未补造失败原因。
- `P3-observation.md` §2 第 39–43 行照抄的 4 条与 json 逐条一致，并自述「另有两处失败由 `success=False` 体现……二者 `failure` 字段均为 `None`，未清洗、未重跑」。
- 三份 json 的 `attempts` 分布同为 T7C 1 / T7D 1 / T8 2，仅堆积尝试的 `observed` 按实例不同（P1 `req_0my16cszr_542b96|image||30000`、P2 `req_0my16cxol_7d092b|image||30000`、P3 `req_0my16cwk7_ecbee1|image||30000`）。

### 2.4 `build.commit` 与 `tool_sha256`

- 三份 json `build.commit` 同为 `2d9d06efabdae6b089889a4fa26ee04e418953bf`（前 8 位 `2d9d06ef`）、`build.tool_sha256` 同为 `d429d9f4756d2f60b1131aa76dd5ea58af2ec09a3dc1f02d1e7d4431b2cc37c6`（前 12 位 `d429d9f4756d`），`name=week16-stable`、`branch=week-15`、`dirty=true`；与 `week16-test-design.md` §1 冻结表、`week16-analysis.md` 头部一致。
- **独立佐证**：我实算当前 `server/tools/task_test_week16.py` 的 sha256 = `d429d9f4756d2f60b1131aa76dd5ea58af2ec09a3dc1f02d1e7d4431b2cc37c6`，与三份记录的 `tool_sha256` 完整值相同，执行器确实未变。
- `P3-observation.md` §0 自述 commit / sha256 前 12 位无误；§4 对 P1 的「`build.commit`、`tool_sha256` 前 12 位一致」结论成立。
- 差异仅在独立实例数据：`run_at` P1 `2026-12-24T06:22:19.499122+00:00`、P2 `2026-12-24T06:22:25.350576+00:00`、P3 `2026-12-24T06:22:23.936437+00:00`。`P3-observation.md` §4 列的差异项（`total_duration_ms` P1=2239 / P3=2457，差 218ms；T2 272/339；T8 284/292；`run_at` P1 早于 P3 约 4.4 秒；T1 `status_answer` 时刻 14:22:20 / 14:22:25）全部与 json 吻合，属正常实例差异，不构成数据矛盾。

### 2.5 Q1/Q2 与客观字段是否矛盾（专家偏差）

- **Q1**：引述「图像采集完成：服务端 14:22:25 收到画面（实拍）。 要重拍一张吗？（说"重拍"或"忽略"）」与 `P3.json` T1 seq 4 `observed.answer` 一致（观察记录用直角引号、json 用中文弯引号，仅书写形式差异）；T1 `objective` 为 `ask_open=true`、`label="occluded"`、`status_mentions_choice=true`、`ground_truth_waiting_for="系统在等你决定要不要重拍（说重拍或忽略）"`。Q1 答"等我决定要不要重拍"吻合，**无矛盾**。
- **Q2**：引述「设备正在执行采集（进度 —%）。」= T6 seq 6 `observed.answer` = `objective.system_answer`；前一步「已受理：采集指令 `req_0my16ctsr_6242fc` …请稍候。」与 T6 seq 3 `observed.answer` 一致。Q2 答"设备正忙，系统等当前采集被设备执行完、此刻不在等我表态重拍"并给出下一步（等／再问状态／说"取消"／之后"重拍"），按 `week16-test-design.md` §4 口径可判正确（对应 `week16-analysis.md` §3 状态理解正确率 6/6 = 100%）。
- **但客观侧恰相反**：T6 `success=false`、`told_unusable=false`、`recoverable_hint=false`（只有 `told_waiting=true`）、`analyze_ask_note="task_busy"`，而 `ground_truth_waiting_for` 还包含"画面不可用但因设备忙暂不询问"这一 Q2 未推出的信息。Q2 自己也如实承认「这句回答没有说'在等我做什么'，也没告诉我下一步能做什么；'能不能取消''要不要重拍'是我自己推的，不是系统提示给的，当时确实有点困惑」。⇒ 主观"判断正确"与系统侧"告知失败"并存**不是数据矛盾，而是专家偏差**：熟悉实现的同伴把系统没说的信息补上了，100% 状态理解正确率不能用来证明"用户看得懂"。这与 `week16-analysis.md` §3 的结论一致，我独立复核后同意。
- **我额外看到的一处主观/客观落差**：Q2 的下一步是"再问一次'图像采集完成了吗'看进度"，但 T6 seq 6 问状态得到的正是同一句「设备正在执行采集（进度 —%）。」——忙态下再问状态拿不到进度，"进度 —%"是不可读占位符；同伴自创的恢复策略在客观记录里并不奏效，这比"专家偏差"更具体地说明 `recoverable_hint=false` 的影响。
- 同一句 T6 回答被读成不同状态：`P1-observation.md` §2 T6 写「画面不可用，马上要来问我重不重拍、我该准备表态」，`P3-observation.md` §2 T6 写「读不出它在等我做什么、下一步能做什么」；与 `P3-observation.md` §4 及 `week16-analysis.md` §8 的疑点记录一致，佐证忙态话术歧义。

### 2.6 有无补造参与者或数据的痕迹

- 只存在 P1/P2/P3 三份 `peer` 记录，各 `sample_count=1`，`run_at` 互不相同且与各自观察记录 §0 自述一致（P3 `run_at=2026-12-24T06:22:23.936437+00:00`、`finished_at=2026-12-24T06:22:38.253802+00:00`）；`week16-analysis.md` 明确 `MIG.json`、`week16-postfix/POSTFIX.json` 不计入同伴样本；`week16-raw/` 内没有第 4 份 peer json 或第 4 份观察记录。三份记录的失败任务、`attempts`、`failure=None` 均在。**未发现补造或清洗痕迹。**
- `P3-observation.md` §4 复核 P1 时列出的 11 个最长 `elapsed_ms`（T1=31、T2=34、T3=51、T4=43、T5=39、T6=53、T7A=13、T7B=17、T7C=49、T7D=33、T8=44）与 `P1.json` 逐项吻合；其「未发现补造/清洗」结论成立。
- 一处时点差异（非补造）：`P3-observation.md` §4 写「`P1-observation.md` 第 4 节仍为'待 `P2-observation.md` 出现后补写'……在我读取时未完成」，而我此刻读到的 `P1-observation.md` §4 已完成 P1→P2 复核（`week16-analysis.md` §8 亦记为完成）。这符合"P3 复核早于 P1 补写"的时间顺序，属时点陈述，不构成数据矛盾；我无法回到 P3 复核当时核验那一瞬间的文件状态（见 §5）。

### 2.7 `P2-observation.md` §4 的"待补写"痕迹

仍**原样保留**：第 59 行 `## 4. 交叉复核（同班交叉测试）`，第 61 行「（待 `P3.json` 与 `P3-observation.md` 均出现后补写）」，第 63 行 `## 5. 适用边界声明`；与 `week16-analysis.md` §1/§8 的中断痕迹记载一致。我未改动该文件，也未在 §4 内补写任何内容；本复核以独立文件呈现，不冒充 P2 的署名复核。复核时 `git status --short` 为空（工作区干净），当前 HEAD `e8809f4562e2e03984a9be64214b8f304c125a53`，与冻结的 `build.commit=2d9d06ef…`（`week-15` 分支 HEAD）不同属后续提交演进，`build.dirty=true` 的如实说明不受影响。

## 3. 主观复核结论

**我认为 P3 的记录可信**，且 P3 §4 对 P1 的复核结论我也核实为成立。理由（均为我实际读到的数值）：`summary` 11/9/2/4 与 11 个任务的 `success`、`attempts` 自洽；§2 表格 11 组耗时/轮询数值逐项对得上；T6 与 T7C 的关键字段在三份记录间逐值一致；4 条 `attempts` 含唯一 `ok=false` 原样保留、`failure=None` 未补造；`build.commit` / `tool_sha256` 与其他同伴一致且我能用当前执行器文件实算对上；没有第 4 位参与者或清洗痕迹。这只代表"文件级一致 + 我作为同班同伴的主观判断"，不等于独立证明运行过程真实发生（见 §5）。

从 **Q2 / T6 / T7C** 读出的体验问题（我的主观阅读，与 `week16-analysis.md` §4/§5 的 E1/E2 对应）：

1. **T6 / Q2**：状态回答只说"在忙"（`told_waiting=true`），不说画面不可用、不说为何压住重拍询问、也不给可执行的下一步（`told_unusable=false`、`recoverable_hint=false`），"进度 —%"不可读。Q2 里的"正确"是同伴靠经验推出来的，系统客观上是 `success=false`（三份皆失败）；连 P3 自创的"再问一次状态看进度"也只会拿到同一句忙态回答。这是"用户看得懂、操作得了"在忙态不成立的核心证据。
2. **T7C**：第二次"重拍"仍回「已受理：重拍指令 `req_0my16cwkq_57c1d9` 已下发 …… 新画面会带上新的采集时刻，不会和上一张混在一起。」，把"采集时刻不混"说成安全信号，掩盖了 `commands_before=1 → commands_after=2` 的指令堆积；`followup_blocked=true`，`attempts` 里领到的是旧指令 `req_0my16cwk7_ecbee1|image||30000`（`ok=false`），系统也没有"已有未终结指令"的提示、失败后不给恢复动作。P3 §2 如实记下把这个回答误读成"只是重复确认、不会新建指令"，正说明话术在误导用户。
3. **共同点**：系统的忙态回答与失败提示只给状态或原因，不给"人能做的下一步"。P3 在 T7D、T8 也记了 409「该询问已处理（confirmed），不能重复表态」只解释原因；T8 恢复要靠状态回答「图像指令 `req_0my16cyl2_c797c2` 仍在等待设备领取。」自己猜动作，且 `recovery_actor` 如实标注完成当前指令属设备侧、由主持人用模拟板卡完成、用户不可直接触达——与 `week16-analysis.md` §3「恢复成功率 3/3 证明的是系统能回到可操作状态，不是用户自己能修好」的边界一致。

结论边界：n=3 位自愿成年同伴的形成性测试，合成字节回放（`replay-rule-1`）+ `claim` 模拟 ESP32-S3 + 本机 127.0.0.1，只适用于 `week16-stable @ 2d9d06ef`；不外推目标用户、儿童或老人群体；满意度 3 只作附注，不作任务成功证据；不做统计推断。

## 4. 明确声明

**本复核不计入 n=3 同伴任务样本，不构成第 4 位任务参与者，不修改 P2 原有的待补写痕迹，不补造数据。** 我没有真实运行执行器、没有产生新的 `<peer>.json` 或观察记录、没有新增任何任务观察，也没有修改/删除任何已有文件或提交/推送 git；本文件是唯一新建产物，仅用于补足 `week16-analysis.md` §8/§10 所记的「P2→P3 主观交叉复核缺口」，且不冒充 P2 的署名复核，只是 P4 对 P3 记录的一次同班交叉复核。

## 5. 无法核验的部分

- **运行过程本身**：我未（也不应）重跑 `task_test_week16.py`，无法独立证明 P3 在 `run_at=2026-12-24T06:22:23.936437+00:00` 真实运行；只能核验落盘记录的内部一致性，以及执行器文件当前 sha256 与 `build.tool_sha256` 一致。
- **主观作答过程**：Q1/Q2 是否真的"未查看 `objective.ground_truth_waiting_for` 及判分字段"（`P3-observation.md` §1 第 15 行自述）无法从文件反推；状态理解 6/6 的判分由汇总者按既定口径给出，我只核对了口径与引述文本。
- **会话中断与复核时序**：P2 会话因网络 502 中断、`P1→P2` / `P3→P1` 复核的完成顺序，来自 `week16-analysis.md` §1/§8 与 `P3-observation.md` §4 的转述，我无法独立核验网络事件；P3 复核瞬间 `P1-observation.md` §4 的"待补写"状态也无法回溯，只能确认此刻已完成。
- **设备侧动作**：`recovery_actor` 所述主持人用模拟板卡完成 claim/传图/回执，属文件外的人为动作，无法从 json 侧验证。
- **范围外材料**：`week16-postfix/POSTFIX.json`、`week16-raw/MIG.json`、`week9-test-record.md` 不在本次复核范围；本复核不重算 `week16-analysis.md` 的任何指标口径，也不给置信区间或显著性结论。
