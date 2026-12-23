# 文档索引

本目录只收录当前开发所需的专题文档和明确标注的历史归档。项目入口、运行方式和事实边界以本页链接的文档为准，不再维护重复的中英文副本。

## 项目入口

| 文档 | 受众 | 作用 |
| --- | --- | --- |
| [`qa/continuation-recovery-2026-09-15.md`](qa/continuation-recovery-2026-09-15.md) | 产品、测试与研发 | 旧“继续”任务丢失目标的根因、恢复确认流程及验证记录 |
| [`functional-inventory-2026-09-14.md`](functional-inventory-2026-09-14.md) | 产品、测试与研发 | 按实际代码整理的完整功能清单，含入口、实现范围、角色权限、可选集成和未完成项 |
| [`README.md`](../README.md) | 所有人 | 产品能力、架构、最短启动路径和文档入口 |
| [`development.md`](development.md) | 开发与交接人员 | 环境、目录、双服务启动、测试、安全边界和排障 |
| [`DEPLOY.md`](../DEPLOY.md) | 运维 | Docker Compose、生产配置、上线检查和更新流程 |
| [`AGENTS.md`](../AGENTS.md) | 代码代理 | 建模及验收边界、模型与沙箱要求、部署约定 |
| [`qa/code-review/USAGE.md`](qa/code-review/USAGE.md) | 开发者与代码代理 | 代码审阅、回归检查与测试证据记录说明 |
| [`backend/benchmark/README.md`](../backend/benchmark/README.md) | 模型/生成链路维护者 | 真实 LLM + sandbox 的手动评测基线 |

## MCAD 架构验收

| 文档 | 作用 |
| --- | --- |
| [外部 CAD 插件退役复核摘要](qa/code-review/references/review-memory/2026-12-02-17657d3-codex-plugin-cleanup.md) | 退役范围、历史数据归档与恢复边界。完整报告只保存在本机 |
| [`qa/task-state-2026-09-13.md`](qa/task-state-2026-09-13.md) | 手机壳反馈的五状态整改、原需求重试、候选/草稿边界、真实浏览器与独立量测证据及剩余限制 |
| [`qa/native-coediting-2026-09-13.md`](qa/native-coediting-2026-09-13.md) | 2026-09-13 方案差异、共同编辑实现、端云与 Agent 架构、T01–T19 真实验证及开发阶段额度 / CI 状态；后续上线见部署报告 |
| [`qa/acceptance-remediation-2026-09-10.md`](qa/acceptance-remediation-2026-09-10.md) | 2026-09-10 整改记录和未通过项。部分原始证据缺失 |
| [`qa/cloud-cad-fusion-2026-09-09.md`](qa/cloud-cad-fusion-2026-09-09.md) | 历史融合测试及交接记录；整体完成结论已被独立验收推翻 |
| [`cloud-documents.md`](cloud-documents.md) | 云文档版本权威、自动派发、特征协作、组件场景、分支与草图的真实调用链及边界 |
| [`engineering-compute.md`](engineering-compute.md) | 真实有限元、外轮廓 CAM、不可变修订证据、Agent 上下文与运行边界 |
| [`qa/cloud-document-p0.md`](qa/cloud-document-p0.md) | 2026-09-08 早期 P0 融合的真实服务、浏览器、内核和回归证据 |
| [`qa/mcad-m0-report.md`](qa/mcad-m0-report.md) | 固定 Runtime、统一 ExecutionBackend 与隔离执行的 M0 证据 |
| [`qa/mcad-m1-report.md`](qa/mcad-m1-report.md) | PostgreSQL、Temporal、不可变 Artifact、Revision、WebSocket 和真实 Podman 的 M1 验收结果 |

## 生成的测试资料

- `.gstack/qa-reports/**`、`frontend/qa/**`、测试截图和 benchmark reports 是测试证据或 harness，不是产品文档入口；其中 `.gstack` 与 benchmark 输出已被 Git 忽略。

## 架构与设计依据

- [设计状态与验收](architecture/design-state.md) 说明需求版本、独立验收与历史兼容范围。
- [模块边界](architecture/module-boundaries.md) 说明模块归属、依赖方向和回归检查。
- [`releases-and-local-bridge.md`](releases-and-local-bridge.md)：命名发布、原生 BOM、同修订工程证据和本地文件交付；安装方式、权限、恢复行为与外部环境边界。

- [`superpowers/specs/2026-07-25-commercial-mcad-execution-design.md`](superpowers/specs/2026-07-25-commercial-mcad-execution-design.md)
  定义 M0 本地 MCAD、M1 持久控制平面和 M2 隔离计算扩展的已批准目标、边界与真实验收要求。
- [`superpowers/specs/2026-08-12-durable-agent-fusion-design.md`](superpowers/specs/2026-08-12-durable-agent-fusion-design.md)
  定义已落地的 V2 Durable Agent 规划、建模、修复、几何/视觉/DFM 验证和候选版本封存边界。

## 历史归档

- [工程实施与评测索引](archive/engineering-history.md) 按日期和用途区分阶段计划、设计规范、原生建模报告、失败记录与复测。
- [审阅摘要](qa/code-review/references/review-memory/README.md) 保留可复用的检查方法。标有“本机归档”的文件名相对 `docs/qa/code-review/`，原报告及重放材料未随仓库分发。

- [`archive/forgecad-roadmap-2026-07.md`](archive/forgecad-roadmap-2026-07.md)：从旧 `NEXT.md` 提炼的产品研究和候选路线。它不是当前实现清单、排期或接口合同。
- [`archive/agent-orchestration-upgrade-2026-07.md`](archive/agent-orchestration-upgrade-2026-07.md)：2026-07 的进程内 Agent 编排比较稿；旧架构和实施清单已废弃。
- [`archive/cadam-orchestration-borrowed-advantages-2026-08.md`](archive/cadam-orchestration-borrowed-advantages-2026-08.md)：Durable Agent 融合 CADAM 编排优点的历史决策记录；当前事实以实现、设计规范和 M1 验收报告为准。

## 腾讯云发布记录

下表按报告日期索引仓库内的历史记录。核对当前运行版本时，查阅[部署说明](../deploy/tencent/README.md)，对照目标发布目录的源码清单、实际容器镜像摘要和服务就绪状态。

| 日期 | 历史记录 | 可核对的范围 |
|---|---|---|
| 2026-09-30 | [工程验收修复](qa/acceptance-fixes-20260930/README.md) | 几何验收、交付格式、[部署摘要](qa/acceptance-fixes-20260930/evidence/deployment.json)及未复验项 |
| 2026-09-23 | [反馈修复与复验](qa/deployments/2026-09-23-acceptance-fixes/README.md) | 该批修复及[源码清单](qa/deployments/2026-09-23-acceptance-fixes/source-manifest.json) |
| 2026-09-22 | [腾讯云发布](qa/deployments/2026-09-22-tencent-release/README.md) | 发布批次、验证和回退依据 |
| 2026-09-15 | [继续任务修复](qa/continuation-recovery-2026-09-15.md) | 旧任务恢复和确认流程 |
| 2026-09-13 | [部署验证](qa/tencent-deployment-2026-09-13.md)与[共同编辑实施记录](qa/native-coediting-2026-09-13.md) | 当时的部署结果、模型额度及验收限制 |
| 2026-09-11 | [独立部署验证](qa/tencent-deployment-2026-09-11.md) | 早期新旧站隔离，部分原件缺失 |

## 维护规则

1. `README.md` 只保留项目概览和最短路径；开发细节进入 `development.md`，生产运维进入 `DEPLOY.md`。
2. 新文档必须从本索引或 `README.md` 可发现，并明确受众与事实来源。
3. 带日期的调研/验收结论要写清核对日期；环境限制不能用“当前开发机”这类会迅速失效的表述。
4. 不把 Mock、计划、测试替身或尚未接通的外部能力写成已实现。
5. 删除或移动文档前先搜索文件名、Markdown 链接、脚本和 CI 引用，并在修改后执行本地链接检查。
