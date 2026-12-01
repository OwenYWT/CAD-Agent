# 开发者批量评测快速开始

以下命令均在 PowerShell 中执行。批量评测不需要启动前端；需要数据库、Temporal、Podman、CAD-Agent Worker 和 API 已正常可用。

在启动 Worker 和运行批量 CLI 的两个终端里，都先设置 `$env:CAD_TEST_DATASET_ROOT = 'D:\project\projectcad\CAD_test'`。如果自定义报告目录，在 Worker、API 和 CLI 三个终端里都把 `CAD_EVALUATION_REPORT_ROOT` 指向同一个共享目录，再启动进程。`--dataset-root` 和 `--report-root` 用于校验当前进程配置，不会修改已启动的 Worker。

## 第一步：启动 Worker

打开第一个终端：

```powershell
cd D:\project\projectcad\CAD-Agent\backend
python -X utf8 -m app.workers.run --evaluation-mode observe
```

保持该终端运行。看到 Worker 开始轮询后再继续。

## 第二步：启动 API

打开第二个终端：

```powershell
cd D:\project\projectcad\CAD-Agent\backend
python -X utf8 -m app.run --host 127.0.0.1 --port 8000 --evaluation-mode observe
```

保持该终端运行。批量命令主要依赖 Worker、Temporal 和数据库；API 保持运行便于同时查看系统状态。

## 第三步：切换到后端目录

打开第三个终端：

```powershell
cd D:\project\projectcad\CAD-Agent\backend
```

## 第四步：创建专用评测文档并获取 UUID

每个批量评测工作区使用一个独立文档。执行下面的一行命令：

```powershell
python -X utf8 -c "import asyncio; from uuid import uuid4; from app.domain.identity import local_anonymous_principal; from app.services.durable_submission import ensure_workspace_identity; session_id='benchmark-'+uuid4().hex; panel_id='panel-'+uuid4().hex; identity=asyncio.run(ensure_workspace_identity(local_anonymous_principal(), session_id=session_id, panel_id=panel_id, title='CADTest benchmark', user_id=None)); print('DOCUMENT_ID='+str(identity.branch_id)); print('PROJECT_ID='+str(identity.project_id)); print('BASE_REVISION_ID='+str(identity.head_revision_id))"
```

复制输出中的 `DOCUMENT_ID`。批量命令使用的是这个值，不是任务 ID、Workflow ID 或 Project ID。

## 第五步：检查数据集

先验证数据集完整性：

```powershell
python -X utf8 -m benchmark.cad_test_batch dataset-check `
  --dataset-root "D:\project\projectcad\CAD_test"
```

看到 `"status": "validated"` 后继续。数据集代码由 CAD-Agent 自己执行，`CAD_test` 目录只提供数据和真值文件。

## 第六步：先跑一个 Case

把 `<DOCUMENT_ID>` 替换为第四步输出的 UUID：

```powershell
python -X utf8 -m benchmark.cad_test_batch live `
  --dataset-root "D:\project\projectcad\CAD_test" `
  --cases ctb-00000007 `
  --repeat 1 `
  --document-id <DOCUMENT_ID>
```

命令结束后会打印报告路径。即使命令返回退出码 `1`，也要先查看报告；这表示评测中有失败，不代表报告没有生成。

## 第七步：查看单 Case 报告

报告目录类似：

```text
D:\project\projectcad\CAD-Agent\backend\benchmark\reports\cad_test\20261125T......\
```

打开其中的：

```text
report.html
```

`report.json` 是机器可读原始报告，`report.html` 是开发者阅读报告。HTML 中可以查看最终通过、CADTest、Live 过程、工具调用、阶段耗时、时间线、失败分类和 Case 详情。

## 第八步：运行完整数据集

确认单 Case 流程正常后，再运行全部 Case。下面以每个 Case 重复 5 次为例：

```powershell
python -X utf8 -m benchmark.cad_test_batch live `
  --dataset-root "D:\project\projectcad\CAD_test" `
  --cases all `
  --limit 100 `
  --repeat 5 `
  --document-id <DOCUMENT_ID>
```

完整报告仍会写入：

```text
D:\project\projectcad\CAD-Agent\backend\benchmark\reports\cad_test\<run-id>\report.json
D:\project\projectcad\CAD-Agent\backend\benchmark\reports\cad_test\<run-id>\report.html
```

## 第九步：报告查看顺序

打开 `report.html` 后按以下顺序查看：

1. **最终通过**：严格最终门槛，必须同时满足任务成功结束、Live 完成、产物交付、CADTest 通过和原生产物验证通过。失败、取消或超时的任务即使已有正确几何评分，也不会计为最终通过。
2. **Case 成功覆盖率**：一个 Case 至少有一次严格通过。
3. **稳定成功率**：一个 Case 的所有重复运行都严格通过。
4. **CADTest 记录覆盖率**：只在已经有可交付产物的运行中计算 CADTest 记录比例。
5. **难度分层**：比较 `basic`、`combined`、`complex` 的退化情况。
6. **失败分类和 Case 详情**：定位最早失败的工具调用、阶段耗时和完整 Live 证据。

## 可选：只对已有 STEP 文件评分

不提交新 Workflow，只评分已有 STEP：

```powershell
python -X utf8 -m benchmark.cad_test_batch score `
  --dataset-root "D:\project\projectcad\CAD_test" `
  --case ctb-00000007 `
  --step "D:\path\to\result.step" `
  --out ".\benchmark\reports\cad_test\manual-ctb-00000007"
```

单 STEP 评分只验证 STEP，不代表完整交付通过。若传入 `--fcstd` 或 `--stl`，则进入完整交付模式，两者必须同时提供；缺件、STEP 未通过、原生校验失败或无法执行时，`result.json` 不会标记为通过，命令返回非零退出码。

手工补录到 Live 报告（`benchmark.cad_test_live`）要求 Worker 已写入该候选的封存制品摘要。输入必须逐份匹配封存大小和 SHA-256；历史报告没有封存摘要时，请使用修复后的 Worker 重新跑评测，不要使用另一套模型补填结果。

Live 报告的 `cad_test_seal.worker_build_id` 来自封存候选的 Worker，封存后不可替换。`cad_test.identity.worker_build_id` 保留此身份，`evaluator_build_id` 单独记录评分 Worker；配置了预期 build ID 时，两者都必须匹配，缺失身份也会阻断评分。旧报告缺少生成者身份时，需要重新运行，不能通过补录把评分者身份冒充成生成者身份。

`cad_test_history` 按顺序保存不同评分证据的摘要、时间、完整规范化证据及是否应用。相同证据重放不会重复记账；临时阻塞可以由后续真实评分恢复。真实评分完成后的诊断错误只追加历史，保留已有评分；不同真实评分出现冲突时，最终状态变为 `blocked`，原因是 `cad_test_conflicting_scored_results`。评分、历史和对应时间线事件在同一次报告事务中写入。

补录 CLI 的 `cad_test` 表示本次操作结果，`canonical_cad_test` 表示该写入事务完成时保留的正式成绩。`attachment` 提供本次证据的 `attempt_id`、`applied` 和 `replayed`；`applied` 说明该证据首次入账时是否应用，`replayed` 表示本次是否重放已记录证据。回执从报告写入事务直接返回，不通过读取最后一条历史推断。非法补录即使面对已有通过成绩，也输出本次 `blocked` 并退出 1；合法且没有成绩冲突的通过结果退出 0。缺失回执同样退出 1。

自动 observation activity 的去重与批量报告等待终态分别判断：已有 `passed/failed/not_applicable` 或 `cad_test_conflicting_scored_results` 冲突时保留去重；普通 `blocked/error` 不再阻止后续 activity 调用评分。此规则允许临时缺少封存信息后的恢复，不代表自动重新派发已经完成的 Temporal workflow，也不增加无限重试。

二维比较按线段和圆弧的覆盖范围及重复次数核对，支持圆与拼接圆弧、折线与分段直线之间的等价表达；缺口、重叠或重复几何仍会失败。三维交付要求 STL 闭合、无非流形及自相交，检查实际包围盒位置，并比较 STL 与 STEP 的边界表面。表面偏差按 STL 网格顶点/三角形重心到 STEP 边界面，以及 STEP 三角化顶点/重心到 STL 网格表面双向采样；采样最大距离不得超过 `max(0.05 mm, STEP 包围盒对角线 × 0.001)`。另将 STL 网格转成实体，要求实体数量一致且体积差不超过 STEP 体积的 0.5%（绝对下限 `1e-5 mm³`），用于约束曲面离散误差。边界偏差与体积条件共同决定 STL 匹配；这不证明原生参数可编辑性，也不覆盖题目真值合同未编码的要求。

三维 CADTest 的评分模式由每题哈希绑定的 `semantic_review` 指定：`fixed_reference` 要求通过 `reference_solid_equivalence`；候选 STEP 与独立参考 STEP 在原始毫米世界坐标中比较实体占据空间，不做平移、旋转或比例对齐。实体双向差体积上限为 `max(1e-7 mm³, reference_volume × 1e-9)`，各包围盒端点偏差上限为 `1e-5 mm`。`invariant_checks` 则按审定的 `required_check_ids` 对题目允许的几何自由度做不变量检查，不强制候选与单一参考占据空间完全相同。缺少语义审定或输入摘要不匹配时会阻断评分，不应把阻断解释成模型几何失败。

每题合同绑定参考 STEP、题面、检查文件的 SHA-256、毫米换算、固定坐标系和策略版本，并列出已有 requirement 到必需参考几何检查的映射。缺少参考、缺少哈希绑定、非法单位、参考自身未通过必需检查或布尔计算错误时不能通过；数据加载与 Worker 预检拒绝缺少参考合同的数据集。合同和实际差体积记录在评分 `checks` 中，缺少当前合同证据的三维旧成绩不能作为新报告通过依据；真实重评分保留旧历史并可替代旧的未覆盖成绩。

固定参考模式验证的是与独立参考的几何等价；不变量模式只验证经审定映射到必需检查的要求。两种模式都不声称自动证明题面每一句要求均已覆盖，题目是否满足自然语言仍需人工审定并绑定题面、参考和检查文件摘要。生产批量运行前应确认所选三维 Case 的 `semantic_review.status` 为 `approved`；未审定 Case 会在评分阶段 `blocked`，并非普通模型失败。100 个参考模型自身通过不等于题面人工语义审定通过。

## 常见注意事项

- `--document-id` 必须是专用评测文档的 `DOCUMENT_ID`，不要填任务 ID。
- 同一个批量运行不要并发使用同一文档；评测工作区只有一个预期分支头。
- `--document-id` 不能和 `--project-id`、`--branch-id`、`--base-revision-id` 同时使用。
- 每次完整批量测试建议新建一个专用评测文档，避免历史分支头变化影响结果。
- 正常前端使用不需要这些 UUID；这些参数只用于开发者批量评测。
