# 工程实施与评测索引

本页供开发、测试和审阅人员追查历史决定。旧报告中的模型、CAD 版本和验收结论仅适用于记录中的批次。现行模型和执行边界见 [AGENTS.md](../../AGENTS.md)，FreeCAD 版本与分架构校验和见 [沙箱锁文件](../../backend/sandbox/runtime-lock.json)。新任务的需求与独立验收遵循[设计状态与验收](../architecture/design-state.md)。

## 原生建模与工程验收

| 阶段 | 原始材料 | 解读范围 |
|---|---|---|
| 能力规划 | [FreeCAD 能力开放与验证方案](../freecad-complete-capability-and-verification-plan.md) | 用于追溯目标和验收设计，落实情况需查对应报告 |
| 2026-09-27 | [可靠性进度](../native-reliability-progress.md)与[详细报告](../native-reliability-report.md) | 同一轮工作的进度及证据，含未完成的真实模型验收 |
| 2026-09-27 | [额度阻塞记录](../native-eval-rerun-20260927.md)与[补充额度后复测](../native-eval-funded-20260927.md) | 两轮失败单列。复测原评分 7/10，保留 P18 几何反例，不能据此计算工程合格率 |
| 2026-09-27 | [能力开放与工程验收](../freecad-capabilities-and-engineering-acceptance-report-20260927.md) | 核对当批工具、测量和限制 |
| 2026-09-28 | [Agent 工具接入](../freecad-agent-tools-report-20260928.md) | 工具接入后的调用与验收记录 |
| 2026-09-29 | [检查点与曲面验收](../freecad-checkpoints-and-curved-acceptance-report-20260929.md) | 恢复、曲面及需求工具的阶段结果 |
| 2026-09-30 | [工程验收修复](../qa/acceptance-fixes-20260930/README.md) | 后续修复与发布范围，原失败结论保留 |

## 设计规范与实施计划

设计规范说明目标与约束，实施计划记录当时的分工和进度。需要确认功能是否可用时，对照[模块边界](../architecture/module-boundaries.md)、[功能与测试映射](../qa/code-review/references/feature-test-map.json)及对应日期的实测证据。

| 日期 | 主题 | 设计规范 | 实施计划或记录 |
|---|---|---|---|
| 2026-07-25 | 商业 MCAD 执行 | [规范](../superpowers/specs/2026-07-25-commercial-mcad-execution-design.md) | — |
| 2026-07-25 | 本地执行、持久化与私有扩展 | — | [M0](../superpowers/plans/2026-07-25-m0-local-mcad-execution.md)、[M1](../superpowers/plans/2026-07-25-m1-durable-control-plane.md)、[M2](../superpowers/plans/2026-07-25-m2-scalable-private-execution.md) |
| 2026-07-25 | WordsWave 品牌 | [规范](../superpowers/specs/2026-07-25-wordswave-branding-design.md) | [记录](../superpowers/plans/2026-07-25-wordswave-branding.md) |
| 2026-08-12 | 持久化 Agent 融合 | [规范](../superpowers/specs/2026-08-12-durable-agent-fusion-design.md) | [记录](../superpowers/plans/2026-08-12-durable-agent-fusion.md) |
| 2026-08-23 | 核心能力与发布保护 | [规范](../superpowers/specs/2026-08-23-core-capability-release-guard-design.md) | — |
| 2026-08-25 | 工作区框架迁移 | — | [记录](../superpowers/plans/2026-08-25-reference-workspace-shell.md) |
| 2026-08-26 | 前端替换审查 | — | [记录](../superpowers/plans/2026-08-26-frontend-replacement-audit.md) |
| 2026-08-27 | 前端替换修复 | — | [记录](../superpowers/plans/2026-08-27-frontend-replacement-fixes.md) |
| 2026-08-29 | FreeCAD 融合验收 | [规范](../superpowers/specs/2026-08-29-freecad-fusion-acceptance-design.md) | — |
| 2026-08-29 | 对话布局和排版 | [规范](../superpowers/specs/2026-08-29-vertical-conversations-typography-design.md) | [记录](../superpowers/plans/2026-08-29-vertical-conversations-typography.md) |
| 2026-09-07 | 云文档集成 | — | [记录](../superpowers/plans/2026-09-07-cloud-document-integration.md) |
| 2026-09-08 | 云端 CAD 扩展 | — | [记录](../superpowers/plans/2026-09-08-cloud-cad-expansion.md) |
| 2026-09-12 | 原生 MCAD 人机共同编辑 | — | [记录](../superpowers/plans/2026-09-12-native-coediting.md) |
| 2026-09-15 | 旧版审阅工具 | [规范](../superpowers/specs/2026-09-15-cad-agent-review-skill.md) | [记录](../superpowers/plans/2026-09-15-cad-agent-review-skill.md) |
| 2026-11-01 | 可执行 CAD 评测 | [规范](../superpowers/specs/2026-11-01-executable-cad-evaluation-design.md) | [记录](../superpowers/plans/2026-11-01-executable-cad-evaluation.md) |
| 2026-11-03 | 空源码上下文兼容 | — | [记录](../superpowers/plans/2026-11-03-empty-source-context-fix.md) |
| 2026-11-04 | 实时执行评测 | [规范](../superpowers/specs/2026-11-04-live-execution-cad-evaluation-design.md) | [记录](../superpowers/plans/2026-11-04-live-execution-cad-evaluation.md) |
| 2026-11-20 | CadQuery 静态分析 | [规范](../superpowers/specs/2026-11-20-durable-cadquery-static-analysis-design.md) | [记录](../superpowers/plans/2026-11-20-durable-cadquery-static-analysis.md) |
