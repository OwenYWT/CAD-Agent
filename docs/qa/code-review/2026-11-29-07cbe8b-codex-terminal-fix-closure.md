# CAD-Agent 评测终态修复闭环复审

## 结论

- **本轮修复验收：PASS。上一轮两个 P2 已实际复验闭环；在本轮验证范围内，没有发现新的评测可信性阻断问题。**
- **整体声明：PASS_WITH_LIMITATIONS。** 已验证评测身份链、交付校验、终态统计及已审定实体子集的正常/异常路径；不等于原始 100 题题面语义已经全部审定，也不承诺任意模型零误判。
- 不要求再生成 100 题才能关闭本轮缺陷。模型生成成功率与评测是否诚实记录成功/失败是两回事。
- Reviewer：Codex；review ID：`codex-terminal-fix-closure`；2026-11-29，实际服务执行约 19:44–20:00 +08:00。
- HEAD：`07cbe8bef4e266833f30d64bb3c236bca81da670`；分支 `feature/live-cadtest-evaluation`；**包含当前未提交实现和测试，不是裸 HEAD 的认证**。
- 比较基准：本地 `origin/main` / `7508b94d9f4e1cf0a306508d66ab27729db2a18e`，未联网刷新；本次重点差分为上轮实际验收源码至当前工作树。
- 当前业务源码 fingerprint：`c2ece01cf1271e6e32a7418402fa650084ad31f0b0c6d8238c92d9a9a3d0ed30`。
- 审查者未修改业务代码、应用测试、原题库、原报告或 Git 历史；只在 `docs/qa/code-review/` 新增审查脚本和证据，未提交/推送。

证据目录：`docs/qa/code-review/2026-11-29-codex-terminal-fix-closure/`。以下相对证据路径均以该目录为根。

## 范围与调用链

当前工作树有 29 个已跟踪修改路径及未跟踪实现/测试。按逐文件 SHA-256 比较，上轮实际服务验收后，`app/`、`benchmark/`、`sandbox/` 的 Python 实现**只有四个文件变化**，不存在新换一套评分器却沿用旧验收的问题。

| 改动 | 消费链与检查结果 |
| --- | --- |
| `backend/app/workflows/handlers/lifecycle.py:99`，`record_failure` | 已终态时返回数据库真实状态，activity adapter 再交给 `record_workflow_terminal`，不再无条件投影为 failed。真实数据库迟到调用验证通过。 |
| `backend/app/workflows/agent_v2.py:1710` | 新增取消异常分支，用 Temporal patch 保持旧历史重放兼容。逻辑测试覆盖早/晚、signal/direct/wrapped 异常与 patch 开关；10 份真实历史用当前实现重放通过。 |
| `backend/app/services/durable_submission.py:923` | `_compatibility_response` 区分 cancelled/timed_out/failed 的缺省错误语义；保留已有具体诊断；未终结状态仍使用 WorkflowPending。 |
| `backend/benchmark/cad_test_report.py:369` | `_failure_category` 优先采用取消/超时终态；真正失败仍保留需求解析/操作规划等阶段诊断，不被旧 Pending 文案抢占。 |

功能域：06 任务状态与恢复、12 验证证据、14 候选身份、19 交付、24 运行可靠性。没有改变前端结构、数据库 schema、权限政策或评分阈值；本轮不声称重新验收浏览器/权限全域。

## 上轮 P2-1：取消终态不一致——已关闭

使用独立临时 PostgreSQL、独立 bucket、专用 Temporal 队列、原版完整 Worker 和原版 batch CLI，真实提交后调用取消服务。**没有直接伪造取消结果、修改业务代码或改写原报告。**

| 对照 | Workflow | DB / batch / Live | 严格通过 / CLI |
| --- | --- | --- | --- |
| 早期取消复验 1 | `47086352-cd98-4e7f-a302-954d2fafa515` | cancelled / cancelled / cancelled | false / 1 |
| 早期取消复验 2 | `531d70fe-b200-46ea-9392-0e9558c8656b` | cancelled / cancelled / cancelled | false / 1 |
| 早期取消复验 3 | `d936b936-c084-4313-a1cd-c10208b532c7` | cancelled / cancelled / cancelled | false / 1 |
| 完整早期取消控制 | `b2601ae7-d1d6-4eb1-a295-434af53d58e1` | cancelled / cancelled / cancelled | false / 1 |
| 进入 ModelJob 后取消 | `097c7185-3f11-4db4-b6ad-4394d654c3d7` | cancelled / cancelled / cancelled | false / 1 |

重要细节：四次早期取消的 Temporal 历史仍经过 `mcad.record_failure`，因为取消先落数据库，尚未形成 workflow cancel signal；**其 activity 现在正确返回 cancelled，Live 不再变成 failed**。不能虚称每个早期取消都走了新增的 `record_cancel` 分支。进入 ModelJob 后的第五次控制，实际经过 `mcad.record_cancel`，不经过 `mcad.record_failure`。

每个环境还执行了一个真实 provider 连接失败任务：五组均为 DB / batch / Live = failed，`passed=false`、CLI 1。没有用修复取消误伤普通失败路径。

证据：各 `terminal-*/results.json`、`*.history.json`、`*.database.json`；独立汇总在 `final-evidence.json`。前几次 QA 后置核验错误不改变原始服务结果，详见后文。

## 上轮 P2-2：取消显示 Pending——已关闭

上述五次真实取消均复核：

- batch 错误类型为 `WorkflowCancelled`，消息为“任务已取消。”；当前 batch 将错误字典序列化为字符串，复核按真实格式解析。
- HTML 失败分类是“任务已取消”，不再出现“执行超时或仍在运行”。
- JSON 严格通过与 HTML 使用同一终态门控；取消仍然失败退出，不因文字修复变成成功。

证据：`terminal-final/semantic-results.json`、`terminal-active-final/semantic-results.json` 及其原版 HTML。`finalize.py` 还独立核验了之前三组已完成的真实结果。

## 迟到终态与重放

在实际临时数据库中，通过生产 `create_workflow` / `transition_workflow` 建立 succeeded、failed、cancelled、timed_out 四种终态；随后每种状态两次调用生产 `McadWorkflowActivities.record_failure`，未替换 lifecycle、transaction 或观察器。

- 四种终态均返回原状态 + `replayed=true`；两次结果一致，数据库完整行不变。
- Live `session_finished.payload.business_status` 保持真实终态，终结事件仅一条。
- Live 自身是评测会话状态：succeeded 对应 finished、timed_out 对应 failed，这是现有合同；不能要求其枚举与业务状态逐字相同。业务终态仍准确存于事件中。
- 此项是 **SERVICE 证据**，不是四个模型真实生成/超时的端到端证据。`terminal-final/late-terminal-results.json` 与 `terminal-active-final/late-terminal-results.json` 各含完整四状态控制。
- 当前代码重放 **10/10** 份真实 Temporal 历史成功，覆盖修复前后取消、失败和成功历史。证据：`replay-final-results.json`；早先 8 份的结果也保留，没有覆盖。

## 正常生成与评测身份链

重新启动当前源码 Worker，在已审定的两题实体子集上各生成一次，**没有重试生成直到全绿**：

| Case | 真实结果 | 评测结果 |
| --- | --- | --- |
| `ctb-00000007` | succeeded | passed；FCStd / STEP / STL 原生交付通过 |
| `ctb-00003247` | failed：`operation_plan_invalid`，capability lookup repeated without new information | passed=false，保留规划失败诊断 |

批量 **1/2 通过、退出码 1**；独立证据核验退出码 0。这是混合结果应有的行为，不能因为验收脚本返回 0 就声称两题生成都成功。

成功 workflow：`c64138b6-c019-40a9-860d-061bbf6847d4`；生产者/评分者 build：`cad-qa-closure-f66e0f0807-c2ece01cf127`。

核验不是只读报告的 passed 字段，而是交叉检查：准入 case/dataset、实际数据库 committed seal、真实 Temporal seal activity 的执行进程身份、observation 输入与队列、candidate revision、对象存储实际下载的三类文件大小及 SHA-256、评分结果中的摘要。均相符。

该规划失败没有被评分器掩盖；本轮未独立定位规划算法根因，不能仅凭一次失败断言是模型随机性或新代码回归，也不以此否决已经验证的评测终态修复。

证据：`success/live-reports/cad_test/20261129T114509Z_6ee3dedb/report.json`、`success/verified/`、`success/live-evidence-verification.json`。

### 本轮实际补录控制

| 输入 | CLI | 判定 | 原正式成绩 |
| --- | --- | --- | --- |
| 正确原产物复验 | 0 | passed | passed |
| 错 case | 1 | blocked / case identity mismatch | 保留 passed |
| 错 dataset | 1 | blocked / dataset identity mismatch | 保留 passed |
| 错 evaluator build | 1 | blocked / evaluator identity mismatch | 保留 passed |
| 改写 STL 字节 | 1 | blocked / artifact identity mismatch | 保留 passed |

证据：`success/attachments/`。本轮没有通过评分器自报摘要来核对它自身；独立期望来自封存/数据库/历史。

## 其他当前回归证据

| 层次 | 执行项 | 结果与分类 |
| --- | --- | --- |
| 聚焦回归 | terminal_status_contract、live_evaluation_terminal、validation_boundaries、attempt_receipts、report_html | **114 passed**，LOGIC / 文件 SERVICE；包含于后面的宽回归，不重复累加 |
| 相关宽回归 | cad_test*、live_evaluation*、terminal_status_contract、task_retry、agent_v2*、step_reference、native_delivery、dxf_geometry | **428 passed、1 skipped、10 deselected**；选择 `not docker and not llm and not fusion_e2e` |
| 补跑被跳过的测试 | 配置专用 Temporal 测试目标，运行 absent-worker/dedup 测试 | **1 passed**；真实 Temporal + 测试 activity，不冒充原生评分验证 |
| 原生校验 | 当前 `cad_test_native_controls.py`，真实 FreeCAD 容器 | **13/13 passed**；同时要求退出码 0、完成标记与无 Python traceback |
| 两进程文件竞态 | 使用本轮真实成功报告，同步写 seal 和审核事件，32 轮 | **32/32**，seal/event/正式成绩均保留 |
| Temporal replay | 当前 workflow 重放新旧真实历史 | **10/10 passed** |
| 静态检查 | `git diff --check`、feature map validator | 通过；24 domains / 433 paths |

原生正反例包含正确 box/cylinder、保留 Boolean 历史、双实体 assembly、带孔/空腔；错误开放三角形、平移网格、同包围盒不同形状、仅 FCStd 放大、STL 额外盲孔/凹槽。证据：`native-result.json`、`native.stdout.log` 和 `native/`，不是伪造 verifier 成功。

风险扫描按本地 main→HEAD+worktree 执行，保留 `risk-scan.json`。全量扫描包含大量累积 QA 文件，产生 5940 条线索（388 high / 709 medium / 4833 low / 10 info），这些不是 5940 个缺陷。本轮四个变更生产文件的扫描线索为 0，并逐项人工追踪取消、返回值和分类调用链。没有宣称本轮重新人工检查了全部历史 QA 文本。

## 历史证据与本轮证据的区别

前轮 `2026-11-29-codex-fault-closure/RESULT.md` 的 producer 错配、封存前补录与自动评分竞态、真实 Worker 崩溃后生产 10 分钟超时重试、对象存储故障显式 redrive，**本轮没有重新执行**，不把它们算成本轮通过数。

当前源码快照证实相关 observer / runner / store / identity / scorer 与那轮逐字相同；本轮变更只在四个终态相关文件，并已重跑受影响的真实工作流和当前身份/文件/原生/并发控制。此次关闭的是这四处修复及其关联路径，不无限追加“必须重跑所有历史实验”的验收门槛。

## QA 自身问题、环境与清理

- 首次从仓库根运行 QA harness，未加载 backend 工作目录的配置，出现 object store endpoint 未配置。`terminal-one/` 保留失败证据；临时 DB 已导出并关闭。
- `terminal-two`、`terminal-three` 的真实取消/失败都已完成，但 QA 后置断言误把 batch 的字符串 error 当作 dict。保留原结果，修正 QA 解析，在独立目录重新执行；不是产品失败。
- `terminal-four` 的语义检查通过，迟到终态 QA 又误拼 Live 文件名。改用生产 `FileEvaluationStore.path_for` 后在 `terminal-final` 重跑四种终态通过。
- 补充执行中取消控制时，首版 QA 只等 `agent_v2.requirements` activity，但当前实现通过 `ModelJobWorkflow` 子工作流执行，导致 QA 等待超时。原目录 `terminal-active/` 保留，修正观察条件后 `terminal-active-final/` 完成真实控制。
- 新 QA 代码中取消状态预期、Live 会话状态映射、文件路径和活动名称均按真实生产合同核验，不把 QA 自身失败归咎产品或悄悄覆盖历史。
- 所有本轮 source-start/source-end 与结束时源码逐文件一致。原始题库 verify_files 成功，hash 保持 `77c6c137722f3b2fe57059f587aaba7c0d4f37c7f8e06d3180e8553646c089c9`。
- 审定子集 hash 保持 `c5b9118c2899de207186669ed3723a3a0343d827fa3f66beb7032b24ffdc38c6`。只复制到 QA 目录，没有给原题库偷偷加审定标识。
- 所有拥有的 7 个完整 Worker 进程均已停止；临时 PostgreSQL 已导出并停止，原生控制容器已退出。原 postgres/temporal/minio 三个容器未停；隔离 bucket 与证据保留。
- Pydantic `model_kind` warning 仍存在，本轮没有把 warning 冒充测试失败，也未顺便修改它。

## 执行入口与证据

所有 Python 命令设置 `PYTHONDONTWRITEBYTECODE=1`，从 `backend` 执行，pytest 使用 `-p no:cacheprovider`，临时目录/XML 均位于本 QA 目录。

- `run_controls.py terminal-final`：真实早期取消/普通失败及迟到终态；`terminal-active-final`：进入模型子流程后的取消。
- `run_success.py`：当前完整 Worker + 两次真实生成；自动执行 `success/audit_live.py` 核验封存/下载/补录。
- `native_controls.py`、`store_race.py`：当前原生与跨进程控制。
- `replay.py --final`：当前实现重放新旧真实历史。
- `finalize.py`：独立核对源码、题库、终态、原始历史和产物身份；结果在 `final-evidence.json`。
- 测试机器记录：`focused.xml`、`wide.xml`、`temporal.xml`。最后一项在 final-evidence 生成后补跑，单独保留结果。

执行型脚本有证据保留检查。复验应创建新的 QA 根，不要删除/覆盖此次目录来复跑。

## 验收边界

**这轮已不是“还差执行才能闭环”：上轮两个具体缺陷及约定的成功、失败、取消、迟到终态验证已完成，建议接受本轮修复。**

不过，原始 100 题的语义审定状态当前仍为 **100 unreviewed**。这意味着不能宣称原题库所有要求都已由可信检查覆盖，不能将未审定项 blocked 当成生成准确率。该数据集质量工作与本轮终态/防冒用漏洞修复是两条验收线；需要审定的是题面→检查合同，而不是单纯把 100 题跑一遍。

本轮已审定子集只覆盖两个简单实体的解析几何合同；原生检查含数值与网格采样容差，不是任意几何、全部 2D/装配和制造质量的数学证明。二维等相关逻辑回归通过不等于新增完整 2D 产品验收。

知识维护：本轮仅新增报告和 QA 证据；未更改受保护的 canonical Skill/map，未复制知识到 agent-specific 目录。
