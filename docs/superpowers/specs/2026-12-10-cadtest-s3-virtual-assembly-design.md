# CADTest S3 虚拟装配阶段验收设计

## 目标与边界

在现有 `benchmark.cad_test_batch live` 执行流程中，为 S3 增加可追溯的虚拟装配阶段判定。S3 只验收本次 live 尝试产出的同一 CAD 候选，不再次调用模型、不重新生成候选、不改变正式 CADTest 评分、交付文件和命令退出码。

本阶段验证 CAD 装配证据：组件身份/数量、装配关系或配合约束、部件位置与方向，以及契约要求的间隙/干涉检查。它不声称完成真实设备级的装配工程，也不替代用户确认材料、载荷或制造边界。

## 输入与可信边界

1. S3 检查条件来自经题库校验并绑定到当前 case 与 dataset hash 的 `stage_contracts.S3`，不得从模型文本、几何外观或模型自述中推断期望组件、配合或公差。
2. 装配检查针对本次 live workflow 封存的候选原生 CAD 产物。检查器须先验证下载字节数与 SHA-256，再检查原生装配结构/几何；证据记录必须绑定 case ID、dataset hash、workflow ID、candidate revision ID、artifact digest、checker/build identity。
3. S3 结果只投影到阶段报告。检查器不得修改候选、重跑 planner 或调用 CADTest scorer；S2 的正式评分、`results.jsonl`、原模型指标和 CLI 退出码保持原语义。
4. 若现有 worker 产物或回执无法提供上述身份绑定的检查结果，S3 必须返回 `undetermined` 或 `unavailable`，不能以 S2 通过、STEP 可读或 `artifact_gate.passed` 推断 S3 通过。

## 契约与检查结果

S3 合同采用版本化结构，至少明确：

- `case_id`、`dataset_hash` 与适用性；非装配类题目必须由独立题库合同显式标记不适用。
- 预期组件标识/数量及可接受的装配层级。
- 必须存在的装配关系/配合，包含参与组件、关系类型、参考坐标/轴及允许偏差。
- 需要检查的部件间隙或禁止干涉关系；每项要求须可由确定性几何检查器计算。
- 合同自身的版本/摘要，供报告和检查回执交叉校验。

装配检查回执须包含合同摘要、原生候选 artifact 摘要、workflow/case/dataset 身份、各项检查的稳定 ID、`pass`/`fail`/`not_checked` 结果及量化测量（如适用）。仅有自由文本结论不构成检查证据。

## 状态语义

- `passed`：身份完整且所有 required S3 检查通过。
- `failed`：身份完整、检查真实执行，至少一项 required 检查明确不满足。
- `not_applicable`：有效合同明确声明此 case 不涉及装配；不得由缺少合同推导。
- `unavailable`：必要的 Worker、原生 CAD 检查器或候选产物不可用，检查未能完成。
- `undetermined`：合同缺失/无效、身份不匹配、证据不完整或检查器未覆盖所需检查。
- `blocked`：只有在明确的上游业务确认条件阻止装配验证时使用；不能代替普通模型失败。

S3 的 `failed` 是有效评测结果，不意味着流程故障；验收重点是正负对照都能产生可信终态。缺证据不能计为模型失败或通过。

## 报告与兼容性

- 在每次 run 的 `stage_acceptance.S3` 展示状态、原因、合同摘要、候选 artifact 摘要和检查项引用；不把报告展示文字当作原始证据。
- 更新阶段汇总与 HTML，使 `not_applicable` 被单独统计且不进入 S3 适用样本的通过率分母；`undetermined`/`unavailable` 仍显示为闭环缺口。
- 保持现有 live 命令、S1/S2 结果、旧字段、原始 `results.jsonl`、整体通过率及退出码不变。旧报告没有 S3 数据时继续按 legacy/未实现方式展示，不反推阶段通过。
- S3 不具备整体发布放行资格；所有阶段 `release_eligible` 仍为 `false`。

## 验收测试

1. 合同校验：有效装配合同、缺失/篡改合同、错误 case/dataset 绑定、显式不适用。
2. 检查器控制：正确装配通过；缺件、错误配合或真实干涉失败；未检查的 required 项不能通过。
3. 身份控制：错误 workflow、revision、artifact digest、checker build 均不得产生 `passed`。
4. 流程控制：检查器不调用 planner/scorer，不重写候选；同一次 live 批次为每个选中 attempt 产出 S3 状态。
5. 回归：S1/S2、旧报告渲染、`results.jsonl`、汇总和退出码行为保持不变。
6. 真实闭环：在可用的 CAD/Worker 环境下运行一个适用装配 case 和一个明确不适用 case；模型结果可失败，但不得出现伪通过或无说明的漏评分。

## 实施拆分

S3 作为独立阶段提交。先以测试固定合同、检查器回执和状态映射，再接入原生候选检查与 live 报告投影，最后验证报告兼容性和真实小样本。若确认当前执行环境或 artifact 管线无法安全取得与 sealed digest 对应的 FCStd，则先补齐最小的证据传递闭环；在此完成前 S3 保持 `unavailable`/`undetermined`，不降级为文本判断。
