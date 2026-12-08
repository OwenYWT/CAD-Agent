# Execution Report: CADTest S1 最小验收切片

> 本文记录最初 S1 探针实现的历史验证。当前正常验收已接入同一次 `cad_test_batch live`，
> S2 将在后续独立提交接入；当前 S1 范围与后续整理安排见
> [S1/S2 本地整理记录](../../superpowers/plans/2026-12-08-cadtest-s1-s2-consolidation.md)。

> Date: 2026-12-07，Asia/Shanghai  
> Mode: Interactive（用户要求逐阶段交付）

## Summary

- 本次 S1 开发范围 Completed，Manual QA pending；整个七阶段重构未完成。
- 真实调用现有需求规划器，经生产观察适配层保存实际结构化需求，再用预先定义的独立契约检查。
- 支持显式数量/单位、文字相等、缺参询问文字、题面原文引文；未声称实现通用语义裁判或自主知识检索。
- S2–S7 全部 implementation_pending。所有 S1 结果 release_eligible=false，不进入发布放行。

## Phase Results

### S1：工程知识与需求依据

Implemented:

- 独立纯 Python 核心 `backend/cadtest/requirements.py`，不导入 app/benchmark。
- 契约绑定完整 objective、case_id、检查项、单位和容差。拒绝空检查集、重复 ID、未知字段/检查、非法数字。
- 真实 `agent_v2.requirements` 完成时新增内容摘要绑定的 requirements_snapshot；绑定工作流及活动事件，保留原始结构化输出。
- 禁用 observe 时不产生记录。相同结果重复采集幂等；冲突结果、跨工作流、题面变化、损坏摘要、缺事件链接不放行。
- `benchmark.cad_test_s1 live/replay`，默认 120 秒有界执行。超时/错误保留报告，取消保留记录并继续传播。
- 异步超时边界内完成活动取证，保留模型用量上下文；探针完成后恢复原进程评测模式。
- JSON/HTML 七阶段视图、逐项期望/观测值、全尝试分母；旧报告诊断复制不改原文件和历史成绩。
- 旧发布比较器显式拒绝 S1 报告及标记不可发布的诊断副本，返回清晰的门禁失败原因。
- 用户说明：`backend/benchmark/S1.md`。两个预先编写的样例契约位于 `backend/benchmark/cases/s1/`。

Verification:

| 实际执行 | 结果 | 证据 |
| --- | --- | --- |
| 最终代码 plate live，真实模型 | 退出 0，S1 1/1，6/6 显式检查通过 | `backend/benchmark/reports/s1/20261207T135238Z_3b06e14d/report.json`、同目录 HTML/live 原始记录 |
| 最终代码 missing-load live，真实模型 | 退出 0，S1 1/1，4/4 显式检查通过 | `backend/benchmark/reports/s1/20261207T135238Z_c0384112/report.json`、同目录 HTML/live 原始记录 |
| 历史 20261130 报告诊断复制 | 退出 1，10/10 尝试保留，S1 0/10，全部 undetermined | `backend/benchmark/reports/s1/legacy-20261130-s1-preview/report.json`、同目录 HTML |
| 剔除新增 stage 字段后，完整历史 JSON 对象逐字段相等断言 | 通过；原报告含 0 条 requirements_snapshot | 原报告 `backend/benchmark/reports/cad_test/20261130T122532Z_8e646b9f/report.json` |
| 34 个 S1 自动控制 + 120 个相关旧回归（含比较器） | 154 passed，0 skipped | `reports/cadtest-s1/regression.xml` |
| CI 真实 JUnit 消费者检查新增必需节点 | 34 个必需身份均存在且成功，整个该 XML 的 154 项均通过 | `scripts.ci.require_test_report.validate` + backend 清单 S1 子集 |
| 用真实 S1 报告及历史诊断副本分别执行旧比较 CLI | 两次均退出 1，明确 RELEASE GATE: FAIL，说明不可用于发布比较 | `python -X utf8 -m benchmark.compare <报告> <同一报告>` |

历史兼容示例使用 plate 开发契约回放原 10 题，所以具体原题均标 case_contract_missing；另外已检查原报告没有新格式需求证据。
自动测试另有 case_id 匹配但缺证据的旧成绩样例，必须为 undetermined，不允许补判通过。

实际命令（根目录，live/replay 命令先进入 backend）：

```text
python -X utf8 -m benchmark.cad_test_s1 live --contract benchmark/cases/s1/plate.json --timeout 120
python -X utf8 -m benchmark.cad_test_s1 live --contract benchmark/cases/s1/missing-load.json --timeout 120
python -X utf8 -m benchmark.cad_test_s1 replay --contract benchmark/cases/s1/plate.json --input benchmark/reports/cad_test/20261130T122532Z_8e646b9f/report.json --out benchmark/reports/s1/legacy-20261130-s1-preview
python -X utf8 -m pytest -p scripts.ci.pytest_contract backend/tests/test_cadtest_s1.py backend/tests/test_live_evaluation_integration.py backend/tests/test_cad_test_report_html.py backend/tests/test_cadtest_live_batch_closure.py backend/tests/test_eval_cases.py backend/tests/test_live_evaluation_benchmark.py -m "not docker and not llm and not fusion_e2e" -q --junitxml=reports/cadtest-s1/regression.xml --tb=short
python -X utf8 scripts/architecture/check_boundaries.py
git diff --check
```

Notes:

- 两次最终真实执行都直接调用已有需求规划方法；没有启用 DB/Temporal 完整工作流，也没有生成模型文件。
- 确定性正反例使用显式受控输入；真实模型实跑与这些控制分开列明。
- 先写控制测试并观察失败，再实现；测试范围含十倍数量、未知单位、缺字段、遗漏提问、布尔数量、伪造引文、证据绑定、冲突/错误、历史兼容、超时/取消、重复采集和禁用模式。
- 核心文件摘要记录在 S1 结果中，运行原始证据和独立契约随 JSON 保留。哈希不构成恶意文件改写下的数字签名。

## Verification Matrix

- Tests: PASS，154 项相关回归；本次没有声称全部后端 CI 通过。
- Architecture: PASS，`scripts/architecture/check_boundaries.py`；另有纯核心依赖隔离测试。
- Diff whitespace: PASS，`git diff --check`。
- JUnit consumer: PASS，实际 XML + 新增 34 个 backend 必需节点。
- Type-check/build: 本次未运行完整应用构建；本次没有前端、容器、数据库模式变更。
- Manual QA: pending，等待用户检视 S1 报告并运行两个命令。

## Deviations

- 使用 STAGE_ROLLOUT 规定的 S1 最小贯通切片顺序，未一次实现全部 P1–P6 技术目录。
- 适配层直接加在已有 integration 入口；本切片不额外添加空转发桥模块或新存储系统。
- S1 测试位于 `backend/tests/test_cadtest_s1.py`，沿用现有测试收集约定。

## Blockers and Resolutions

- 旧报告没有完整需求输出：保持原成绩，只读兼容展示，S1 标缺证据；不反向从旧成功标记生成新证据。
- 当前无通用外部知识正确性/来源认证/自由文本语义裁判：报告限定为显式检查，不自动推断这些能力通过。
- 确认流程：本次验证缺参询问输出，不证明用户已确认或多轮确认工作流闭环；后续完整工作流验收需另有真实确认记录。
- 环境：真实 LLM 可用。现有 `model_kind` Pydantic 警告仍在；独立探针没有业务 principal，既有日志报告 LLM_USAGE_UNATTRIBUTED。这不作为业务计费链路验收。
- 既有 N1/N2/N3 与旧评分/CI 链路问题不在本 S1 切片修复范围，不能因 S1 通过宣称整个 PR 可合并。

## Follow-ups

用户先核对两个样例与历史兼容报告，复跑 S1 命令；本轮停在此检查点，不自动进入 S2。
只有确认当前支持范围与结果符合预期，才开展 S2 的几何、原生、单位与评分身份重构。

## Changed Files

- Core: `backend/cadtest/__init__.py`、`backend/cadtest/requirements.py`。
- Capture: `backend/app/evaluation/integration.py`、`backend/benchmark/live.py`。
- CLI/report: `backend/benchmark/cad_test_s1.py`、`backend/benchmark/cad_test_report.py`、`backend/benchmark/compare.py`。
- Examples/docs: `backend/benchmark/cases/s1/plate.json`、`missing-load.json`、`backend/benchmark/S1.md`、README。
- Regression/CI: `backend/tests/test_cadtest_s1.py`、`docs/architecture/ci-tests.json`。
- Plan tracking: SUMMARY、STAGE_ROLLOUT、本报告。

起始基线为 7a55de9，保留原有 13 个 tracked 文件的 270 增/52 删修改；开始实现前已记录的差异摘要为
`e68767f9d6b87a47b72a16b06a9b6408e68048a7561c5b1215c00f627ba788bf`。
本轮在其中 README 和 CI 必需清单追加 S1 内容，并在 compare.py 添加阶段报告准入限制；原有修改不回退、不混称本轮修复。
未提交、未推送，未使用子代理。计划不归档，后续六阶段仍待执行。
