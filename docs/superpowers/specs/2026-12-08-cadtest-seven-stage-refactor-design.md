# CADTest 七阶段验收重构设计

## 目标

将现有 CADTest 重构为围绕同一次真实 CAD-Agent 执行进行的七阶段验收，而不是在旧报告旁附加七个标签，也不是为每个阶段另起互不相干的生成/评分流程。常规用户仍通过既有 live 批测入口启动模型生成、评分和交付；阶段验收消费这次执行的真实活动记录、产物与独立评分回执，按阶段记录可追溯结论。

阶段验收是评测与报告层，不改变被测产品的业务目标、候选生成、CAD 交付格式或现有 CADTest 最终几何评分语义。S1–S7 是对同一执行证据的分阶段解释和质量观察，不要求用户为七个阶段重复生成模型。

## 当前问题与证据

1. `benchmark.cad_test_s1 live` 自己调用 `DurableAgentPlanner.requirements_generation`，生成的是独立需求探针，不是 batch live 工作流中的阶段执行。S1 的检查契约通过 `--contract` 手工提供；缺少契约时无法形成有意义的检查结论。
2. `benchmark.cad_test_s2` 只有 `replay`。S2 要求用户另外提供带多个摘要字段的契约，并在已存在的批测报告上重新判断；这使正常命令和验收链分裂。
3. `cadtest.modeling` 再次实现部分评分身份、语义审定和交付核验，而正式评分入口已经由 dataset/reference contract、`cad_test_evidence` 和 `cad_test_gate` 处理。重复策略容易漂移，且独立构造的契约可能与本次实际评分证据不一致。
4. 最近报告 `backend/benchmark/reports/cad_test/20261208T083447Z_ee42897b/report.json` 的 10 次尝试均为 `TemporalWorkerUnavailable: Temporal workflow worker has no active poller`，候选数为 0、评分覆盖率为 0。它证明本次执行环境未闭环，但不构成任何模型能力或 S1/S2 阶段结果的样本。
5. 当前工作区新增的 `cad_test_stages.annotate_batch_report` 会为所有阶段写统一 `undetermined` 占位，HTML 还显示与 S1/S2 真实能力不一致的静态说明。这只是报告装饰，不是阶段验收，设计确认后不应保留为最终实现。

## 阶段含义

阶段名对应用户定义的工程生命周期；本阶段实施范围只打通 S1 和 S2。尚未实现的阶段必须显式显示 `not_implemented` 或 `undetermined`，不得暗示已经执行。

| 阶段 | 验收范围 | 本次实施状态 |
| --- | --- | --- |
| S1 工程知识与需求依据 | 检查本次真实工作流的需求解析、题面绑定、单位/来源/未知项及其可核验依据；不宣称已完成外部知识检索，除非存在可验证来源证据 | 纳入本次设计 |
| S2 设计与建模 | 检查本次候选模型与题目真值/已批准语义约束的几何符合性、评分身份及题目要求的原生交付证据 | 纳入本次设计 |
| S3 虚拟装配 | 装配关系、配合与干涉证据 | 后续阶段 |
| S4 工程验证 | 已声明载荷/边界条件下的计算证据 | 后续阶段 |
| S5 DFM 与修复 | 可制造性检查、修复前后证据及复验闭环 | 后续阶段 |
| S6 工程图 | 图纸、尺寸、公差与模型关联证据 | 后续阶段 |
| S7 制造交付 | 最终文件包、格式/完整性与可追溯交付检查 | 后续阶段 |

阶段状态至少区分 `passed`（具备充分证据且阶段条件满足）、`failed`（证据可信且阶段条件明确不满足）、`blocked`（前置阶段/业务确认阻止继续）、`unavailable`（执行基础设施不可用）、`undetermined`（已执行或已有记录但证据/契约不足）、`not_implemented`（当前版本没有该阶段评估器）。模型能力失败不能与 Worker/配置故障混为一类。

## 推荐架构

### 统一执行入口

保留 `benchmark.cad_test_batch live` 作为常规完整验收入口，沿用其当前 workspace 解析、Worker/数据集预检、Temporal 工作流提交、候选封存、评分、原生交付检查及最终 CLI 退出码契约。不得通过阶段评估另发模型请求或另生成候选。

每个 Case/repeat 继续产生一个产品工作流。对该 workflow 的已记录事件、`live_evaluation` 快照、候选文件摘要和独立 CADTest 评分回执建立只读的 stage evidence context；评估器只消费上下文，不修改候选或正式评分回执。

### 阶段评估器

新增统一阶段评估入口，输入是带有当前 case、dataset、workflow、candidate artifact 和 evaluator/build 身份的证据上下文，输出为每次尝试的阶段结果和证据引用。阶段评估器纯函数化，便于对 live 产生的真实证据做 hermetic replay 测试；replay 只能诊断，不得将历史未绑定记录升级为当前正式结果。

S1 在原工作流的 `agent_v2.requirements` 活动成功后，读取已捕获快照并与本次 case 的独立题面及 S1 标准绑定。标准应由题库/审定数据提供，而不是每次 CLI 手工组装，也不能从模型答案反推期望值。没有可审定的期望/来源时返回 `undetermined`，不能因文本包含或单一数值相等而宣称完成工程知识获取。

S2 不自行重算或复制 CADTest 的评分政策。它消费现有独立评分结果，并以评分系统已验证的 candidate、case、dataset、workflow、worker/evaluator build、reference contract、semantic review 和 artifact 身份为依据，派生 S2 视图。评分明确失败且证据可信时是 `failed`；评分未运行、语义审定缺失或身份不完整时分别报告基础设施状态或 `undetermined`。原生 FCStd 要求跟随 case/delivery contract，不要求二维题。

### 报告与兼容

报告保留既有 schema 和所有 legacy 字段，增加有版本号的 `stage_acceptance`、`stage_summary` 和阶段证据链接。原 `results.jsonl` 是执行记录，不注入报告专属字段。`summary` 中既有模型指标、分母、最终 pass 计算和 `cad_test_batch live` 退出码保持原语义；另提供阶段汇总及评测流程闭环状态，不能用阶段数据覆盖模型分数。

HTML 按阶段展示状态、判定理由、证据来源与阻断归因；不再以固定文案把未实现阶段伪装成已接入，也不能仅显示一个占位的七行表。旧报告仍可渲染，缺少 stage 数据的阶段显示明确的 legacy/unavailable 信息，不从历史 `passed` 倒推阶段结论。

### 失败和退出码

模型评分失败是有效模型结果，照旧由原批测统计和退出码处理。未评分/Worker 不可用仍是流程闭环问题，不得算作模型失败或把分母移除。阶段状态不会静默覆盖主流程退出码；若将来引入显式阶段验收门禁，必须独立定义 CLI 选项与退出码，且在单独设计中批准。

## 分阶段实施与验证

### A. S1/S2 证据接线

- 从 batch live 的单次结果构建有身份绑定的 stage context；S1 直接引用原 workflow 快照，S2 直接引用同一尝试的评分回执。
- 把每 Case 的已审定阶段标准放入可校验题库契约；缺失时保守判定，不要求 CLI 上提供 SHA 拼装参数。
- 消除 S2 与正式评分器之间重复且可能漂移的评分策略；保留经验证可复用的几何评分核心。
- 测试同一次 live 结果即可产出 S1/S2；保证没有第二次模型调用、没有二次评分，运行标识与工件摘要保持一致。

### B. 报告与旧格式

- 对新的 S1/S2 结果渲染逐尝试阶段证据及汇总。
- 对 legacy 报告做只读兼容，不更改已有 `passed`、summary、JSONL 或历史成绩。
- 验证 blocked/unavailable/failed/undetermined 的分类、分母及 CLI 退出码不互相污染。

### C. 独立验证闭环

- 先用 hermetic 单测和 report fixture 证明评分/证据绑定以及负向控制。
- 使用既有 live 命令做小样本真实运行；先确认 Worker 有 poller，并要求至少有正常 workflow 终态和评分覆盖，否则只记录基础设施阻断，不声称阶段验收完成。
- S1、S2 分别通过正例、模型失败例、缺证据例、错题/错数据集/错 artifact 身份例。
- 本次范围完成前不实现 S3–S7，也不改动产品生成/交付流程。

## 清理现状

批准此设计后，撤销尚未提交的“所有阶段统一写 undetermined”报告占位器及相关测试/文档改动。已存在的 S1/S2 commits 不直接整体回滚；先由行为测试明确哪些核心 evaluator 可安全复用，再逐步移除独立验收入口对主验收路径的误导。保留用户已有 QA 临时文件，不使用批量清理或 `git add .`。

## 验收标准

1. 用户只运行现有 `cad_test_batch live` 即可得到候选生成、评分、交付及同次执行的 S1/S2 阶段判断。
2. S1/S2 结果都能追溯到当前 case/dataset/workflow/build/artifact；无证据时不会产生假通过。
3. 对可信模型失败、未评分、Worker unavailable 和评估器缺证据分别得到不同状态。
4. 原始候选、评分器输出、JSONL、legacy 汇总和已有退出码不被阶段标注篡改。
5. 新旧 JSON 均能生成可读 HTML；旧报告不会被静默升级为阶段通过。
6. S1/S2 通过独立自动化正例/负例及现场 live 小样本验证；未完成阶段显式标记未实现。
