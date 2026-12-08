# 当前代码处置与回撤边界

## 回撤方式

这里的“回撤”是删除已被新内核替代的责任和写入口，不是 `git reset` 到早期版本。已有大提交混合业务可靠性、安全边界与评分逻辑，不能整体 revert。

实施第一天先保存当前 diff、文件摘要和测试结果到独立 QA 目录；后续根据本表逐符号替换。历史报告和用户生成的题库/产物不删除。若中途停止，新 run 可以暂停，不能自动退回已知存在假通过漏洞的旧 gate。

## 处置清单

| 当前文件/符号 | 处置 | 保留的责任 / 待移走的责任 |
| --- | --- | --- |
| `backend/benchmark/cad_test_engine/dataset.py:load_dataset` | v1 保留读取兼容；新准入替换 | 不让 v2 从此函数绕过完整 CaseContract；题面/单位/参考必需绑定统一进 admission |
| `backend/benchmark/cad_test_engine/semantic_review.py` | 保留验证原则，迁移绑定规则 | 保留 test_only、reviewer、覆盖和比例绑定；不保留散落的成功判断 |
| `backend/benchmark/cad_test_engine/reference_contract.py` | 拆开参考测量政策与准入 | 容差、对齐政策成为明确契约；调用方不自行拼凑已批准身份 |
| `backend/benchmark/cad_test_engine/score_step.py`、`cq_reference.py` | 优先原样复用算法，适配输出 | 返回几何事实和检查结果；最终 run 合格与否不由脚本单独决定 |
| `backend/benchmark/cad_test_engine/score_dxf.py` | 保留经控制验证的几何算法 | 新准入先检查题面和2D真值绑定；保留远端短线反例 |
| `backend/benchmark/cad_test_engine/check_native_delivery.py`、`native_delivery_selection.py` | 保留 | 原生重开、最终实体选择、STEP/FCStd 一致性是安全边界，不随重构撤销 |
| `backend/app/evaluation/cad_test_runner.py` | 改为执行适配器 | 保留镜像 pin、超时、挂载、真实 hash、退出码；移走 dataset 策略和最终 verdict 拼装；测试脚本替身只作非正式模式 |
| `backend/app/evaluation/cad_test_observer.py` | 收缩为观测与调度适配 | 来源由 bridge 统一读取，状态由 v2 store 判定；预检按所选检查能力，不对纯2D一律要求全部FEA/原生能力 |
| `backend/app/evaluation/integration.py` 中 `_cad_test_*`、`attach_cad_test_*` | 提取至 bridge，旧入口降为适配层 | 保留可信业务来源、对象存储核验和不可变封存；禁止补录者选择新题目/候选覆盖旧身份 |
| `backend/app/evaluation/cad_test_evidence.py` | v1 只读/在途兼容后退役写路径 | v2 不再调用 normalize→merge→再判断；改用 CheckObservation + verdicts + store |
| `backend/app/evaluation/store.py` | 保留通用 live store | 日志、工具调用、事件与普通 observe 不迁移；v2 CADTest 权威结果存独立 run.json，live report 只保存引用和投影 |
| `backend/app/evaluation/contracts.py`、`human_report.py` | 小范围适配 | 保留正常任务过程报告；增加 v2 引用/展示，不把整个文件删掉 |
| `backend/app/workflows/activities.py` | 分离业务结果与评测健康 | 保留活动执行/权限/业务异常；新 run 的观测失败归评测，不导致已封存候选变业务失败；有可靠补发与超时出口后才切换 |
| `backend/app/workflows/cad_test_observation.py` | 保留 Temporal 容器，版本化 payload | 旧历史保持兼容；新 activity 接到 bridge/store；不引入第二个工作流平台 |
| `backend/app/workers/workflow_worker.py`、`backend/app/config.py` | 配置和能力预检适配 | 普通 Worker 不依赖题库；评测 Worker 验证显式配置；注册 schema 分支和稳定 build 来源 |
| `backend/app/services/durable_submission.py`、`backend/app/services/workflow_admission.py` | 仅必要的评测来源传递 | 如现有 source 无法承载 v2 admission ID，增加受控字段并持久绑定；不修改租户、Head、候选语义或通用计划决策 |
| `backend/benchmark/cad_test_batch.py` | 保留命令名，重写编排胶水 | 导入、准入、预分配、提交、等待、恢复、出报告；不内置第二套成功规则 |
| `backend/benchmark/cad_test_live.py` | 降为受控重评分入口 | 不允许任意 case/file 改写生产分数；外部 artifact score 与 agent_live 明确隔离 |
| `backend/benchmark/live.py` | 拆出 CADTest 专属部分 | 保留普通 live benchmark；等待 v2 run revision，移走自造 cad_test_verdict 和重复 gate |
| `backend/benchmark/cad_test_gate.py` | v2 调用方迁完后退役 | 不在新版继续保留 HTML/metrics 专用真假判断 |
| `backend/benchmark/cad_test_report.py` | schema 分派，新模板纯展示 | 旧版显示旧口径；新版只读 StageResult/Summary，不能补判通过 |
| `backend/benchmark/metrics.py`、`compare.py`、`cad_eval.py` | 保留非 CADTest 行为，v2 委托内核 | 不把 legacy 50题、离线证据评测一起重写；v2 与旧来源禁止混算 |
| `scripts/ci/native_contracts.sh` | 改 CADTest 控制的消费合同 | CADTest 由固定魔法数量改为稳定 control IDs 清单逐项校验；其他原生控制不在范围内 |
| `scripts/ci/pytest_contract.py`、`require_test_report.py` | 原则上保留严格性 | 验证真实 JUnit 身份，禁止跳过必需测试；只在增加稳定控制报告校验时加独立模块 |
| `docs/architecture/ci-tests.json`、`modules.json` | 同步新增与迁移 | 必需测试不从“本次发现的测试”自动生成，避免删除测试即自动删门禁；新增包明确归属 M11，桥接按既有 M03 边界 |
| `backend/tests/test_cad_test_*`、`test_cadtest_*` | 逐条映射迁移 | 不整目录删除；有效反例与正例迁入新测试后才移除重复旧实现测试 |

## 明确不回撤的业务能力

- `backend/app/workflows/agent_v2.py` 的规划、取消、建模、几何/视觉/DFM 修复及 seal 行为。
- `backend/app/agent/durable_planner.py`、原生操作与建模内核算法。
- `backend/app/services/document_engineering.py`、`backend/sandbox/freecad_engineering.py` 的已有工程任务；只供适配层读取/能力 fixture 调用。
- 用户确认、权限、租户隔离、候选与已提交修订区分、幂等、旧版本保护。
- 产物归属/大小/摘要、独立真值、语义单位绑定、最终实体选择和原生一致性检查。
- 通用 live telemetry、过程指标、非 CADTest 基线评测和导出功能。

## 当前 13 个工作区修改如何处理

runtime 选择与兼容 helper、dataset 的2D绑定、compare 的跨库/空值处理、相关测试与 CI 修正均保留为现状输入。P1 记录其未闭环项；P2/P4/P5 用新契约替换责任；P6 仅在新消费者测试通过后删除旧重复分支。不能因为要重构就先把现有修复全部撤销。

## 迁移中需要新增的业务接缝

只允许传递 admission/run/attempt 标识、记录已有事件的可信引用、路由版本化评测请求、导出核验后的封存快照。若实施发现必须改规划/生成/用户提交行为才能使一个阶段通过，应登记为能力缺口，本次不扩大范围。

## 部署与构建检查

新增 `backend/cadtest/` 不假设自动包含在所有镜像中。P4 检查 `backend/Dockerfile`、`backend/Dockerfile.reuse-dependencies`、`backend/sandbox/Dockerfile` 的 COPY/挂载范围，以及 `docker-compose.yml`、`deploy/acceptance/compose.yml`、`deploy/tencent/compose.yml` 的评测配置；只有确有依赖遗漏时做最小调整。普通 Worker 启动和评测 Worker 启动分别验证。Windows Podman 与 Linux Docker 必须按各自的实际 CLI 路径和挂载测试，不用单一 mock 宣称两者都可部署。
