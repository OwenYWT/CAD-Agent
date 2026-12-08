# P5：报告、指标、比较与CLI合同

## 目标与前置

随着每个S阶段的权威run接入，立即交付该阶段的JSON、HTML和统计，不等待完整P4或全部七阶段。消费者不再进行各自的真假推断。保留普通benchmark行为，显式区分历史；高级比较和全量汇总在各阶段基础报告稳定后补齐。

## 文件

- 新增 `backend/cadtest/aggregate.py`、`comparison.py`。
- 修改 `backend/benchmark/cad_test_batch.py`、`cad_test_report.py`、`cad_test_gate.py`、`metrics.py`、`compare.py`、`cad_eval.py`、`backend/app/evaluation/human_report.py`。
- 修改 `backend/benchmark/README.md`、`backend/.env.example` 中本次实际新增/保留的配置说明。
- 新增测试 `backend/tests/cadtest_v2/test_aggregate.py`、`test_comparison.py`、`test_reports.py`、`test_cli.py`、`test_legacy_readonly.py`。

## 计划新增/保留的CLI表面

所有命令仍在 `python -m benchmark.cad_test_batch` 下，以下为实现目标，不是当前已可执行接口：

| 命令 | 输入与效果 |
| --- | --- |
| `dataset-import --dataset-root PATH --out PATH --profile NAME` | 只读转换；输出v2快照与逐题覆盖清单；profile仅声明测试范围，不批准语义 |
| `dataset-check --dataset-root PATH` | 校验v2快照、阶段合同、审定与执行资格；列出缺输入/缺能力，不自动修题 |
| `doctor --dataset-root PATH --cases IDS` | 输出所需能力、CLI/Worker配置来源、镜像ID、共享目录和实际预检结果；不将本机检查冒充远程Worker状态 |
| `live --dataset-root PATH --cases all --limit N --repeat N --document-id UUID` | 保留已有主要参数；生成新的agent_live run，不替用户提交候选；正式比较加`--gate-policy PATH`在运行前固定政策 |
| `resume --run PATH` | 使用原manifest、attempt和业务幂等ID恢复；不改变题库或重跑已完成LLM尝试 |
| `capability --dataset-root PATH --cases IDS --out PATH` | 在隔离fixture上调用已有底层能力，独立模式和指标 |
| `score --dataset-root PATH --case ID --artifact PATH --out PATH` | 独立artifact评分；旧`--step`作别名，保留可选`--fcstd`/`--stl`；不自动附着到生产workflow |
| `report --run PATH` | 从已存权威快照重建HTML，不重新评分、不改变状态 |
| `gate --run PATH --policy PATH` | 按固定GatePolicy质量判断；可与live运行成功相分离 |

保留 `benchmark.compare BASE CAND`，按schema路由；v2比较支持 `--policy PATH`，没有有效预先固定政策时只给描述性差异和not_comparable，不假设发布通过。

## 有序任务

- [ ] 先建立固定六行fixture：4通过+2错误、4通过+2产品失败、全未评分、空选题、取消、每题不同重复次数。
- [ ] aggregate统一分母，输出每个ratio的numerator/denominator/value；所有七阶段保留；能力模式不混入agent_live。
- [ ] 定义pass@k辅助指标前置条件；基础设施重试不算新的模型样本，缺失样本显示不可用并保留数量。
- [ ] renderer只读StageResult与Summary，显示执行、验收、原因、证据、阶段覆盖和未验证范围；不再调用旧gate补判。
- [ ] 在overview明确“运行完成”与“质量合格”，每阶段可展开引用实际证据，所有用户字符串HTML转义。
- [ ] comparison固定schema/题库/选择/次数/模式/阶段要求/evaluator/runtime身份；生成模型/代码等只有预声明实验变量才允许不同。
- [ ] GatePolicy显式记录质量阈值、对比轴和基础设施要求，正式运行前写入manifest；gate拒绝不匹配的政策，未绑定的run只能探索性比较。正常产品失败允许计入统计，无需全题100%才生成可信报告。
- [ ] 让旧report走只读legacy renderer，明确旧口径；删除给历史成绩补source后可升级为新通过的路径；v1/v2比较输出not_comparable。
- [ ] CLI使用P4权威run等待终态；持续输出case/repeat、阶段、等待原因和deadline，取消/异常保留run路径以便resume。
- [ ] 实现DESIGN中的退出码合同；`live`成功允许有产品失败，但`score`与`gate`严格按质量结论返回；README提供CI迁移示例。
- [ ] 保持普通`benchmark.eval`、legacy指标、非CADTest过程报告不变；不让新schema全局改变旧报告的含义。
- [ ] 导入当前全题库，产出逐题覆盖清单；缺材料/载荷/关联图纸仍如实列出。不修改用户现有fixed_reference测试审定。

## 验证

backend目录：

```text
python -m pytest tests/cadtest_v2/test_aggregate.py tests/cadtest_v2/test_comparison.py tests/cadtest_v2/test_reports.py tests/cadtest_v2/test_cli.py tests/cadtest_v2/test_legacy_readonly.py -q
python -m pytest tests/test_eval_metrics.py tests/test_eval_cases.py tests/test_cad_test_report_html.py tests/test_live_evaluation_benchmark.py tests/test_process_metric_coverage.py -q
```

必须在测试中实际调用CLI并核对退出码，不只调用内部函数。跨库比较、含null的自比较、纯历史报告、S6未支持、合法几何profile为必需控制。

## 退出条件

- [ ] JSON与HTML所有摘要数字一致；空分母显示不可用；4/6不能以单独100%呈现。
- [ ] dataset/单位/政策/模式/evaluator不同的报告不能发布PASS；声明的生成器变更可以合法比较。
- [ ] `live`退出码与质量gate区别有文档和测试，依赖旧语义的项目脚本全部迁移。
- [ ] 旧报告可查看但不能伪造新证据；report重建不更改权威结果。
