# P3：七阶段验证器与真实能力边界

## 目标与前置

P2最小契约稳定后，按STAGE_ROLLOUT逐个建立S1～S7观察与判定。每个阶段连同所需P4/P5任务闭环后才进入下一个；不得一次写完七个验证器再集成。复用现有算法，不实现缺失产品能力。

## 文件

- 新增 `backend/cadtest/stages/__init__.py` 及七个阶段模块，名称见DESIGN。
- 修改 `backend/app/evaluation/cad_test_runner.py`，必要时最小适配 `backend/benchmark/cad_test_engine/score_step.py`、`score_dxf.py`、`check_native_delivery.py` 的结果封装，不修改其几何语义以迎合测试。
- 新增 `backend/tests/cadtest_v2/test_stage_requirements.py`、`test_stage_modeling.py`、`test_stage_assembly.py`、`test_stage_engineering.py`、`test_stage_manufacturing.py`、`test_stage_drawings.py`、`test_stage_delivery.py`、`test_runtime_controls.py`。
- 同步旧消费者测试 `backend/tests/test_cad_test_runner.py`、`test_cad_test_self_contained.py`；保留挂载/执行来源等原断言目的，只修正运行时路径合同。

## 有序任务

- [ ] 建立固定阶段registry，明确每个check支持的mode、输入证据类型及环境依赖。缺实现返回unsupported，不默认返回通过。
- [ ] S1：验证结构化需求保留、引用摘要与确认事件；给不可独立判断的自由文本输出undetermined，不使用关键词命中率冒充语义正确性。
- [ ] S2：桥接现有STEP/DXF评分，保存实际值、单位、容差和参考政策；参数化要求按原生特征/重算证据检查。
- [ ] S3：对接现有间隙/相交体积输出；测试错误实例、变换和对象；明确不能从零相交推断孔轴对齐。
- [ ] S4：解析已有工程任务与结果，绑定模型/材料/载荷；测试真实结果对明确限值的通过/失败，以及旧模型/错误条件拒绝。
- [ ] S5：区分确定性规则与advisory；绑定工艺与规则版本；修复后检查新模型重验和旧工程证据失效。
- [ ] S6：实现现有独立二维检查与完整关联工程图缺口；测试PDF名称/截图/无尺寸DXF不能冒充完整制造图。
- [ ] S7：按manifest选择必需产物、检查可读性与原生一致性；不得简单累加布尔历史实体或跳过多文件装配。
- [ ] 所有runner同时验证退出码与结构化结果；非零exit、损坏/缺失/陈旧score文件、超时、错误artifact hash必须失败或undetermined，不能救回passed。
- [ ] 将runtime解析、镜像ID规范化与实际执行封装集中；不同tag但同ID不改变评分身份。执行器digest包含实际使用的代码/政策/镜像，展示标签独立。
- [ ] 写真实几何正反例：2D题面变更准入拒绝；远端0.009mm线段；布尔历史单实体；独立部件+总装；只改FCStd比例；单位10倍。
- [ ] 用当前受支持工程fixture运行一次S3真实测量与S4真实求解；S5使用确定性规则。S6只做可支持子范围和unsupported合同，不构造假的完整工程图成功。
- [ ] 保存每条控制的stable ID、输入摘要、命令、退出码、原始输出、期望与实际；mock与RUNTIME分别标注。

## 验证

backend目录：

```text
python -m pytest tests/cadtest_v2/test_stage_requirements.py tests/cadtest_v2/test_stage_modeling.py tests/cadtest_v2/test_stage_assembly.py tests/cadtest_v2/test_stage_engineering.py tests/cadtest_v2/test_stage_manufacturing.py tests/cadtest_v2/test_stage_drawings.py tests/cadtest_v2/test_stage_delivery.py -q
python -m pytest tests/test_native_delivery_selection.py tests/test_dxf_geometry_equivalence.py tests/test_cad_test_self_contained.py tests/test_cad_test_runner.py -m "not docker" -q
python -m pytest tests/cadtest_v2/test_runtime_controls.py -m docker -q
```

真实控制fixture使用已配置的SANDBOX_RUNTIME和不可变评分镜像，不硬编码本机标签。没有容器/求解器时最后一项明确BLOCKED，不能用逻辑测试抵消。

## 退出条件

- [ ] 七阶段均能产出有边界的StageResult；S6未支持不阻止框架验收，但不能使要求S6的题通过。
- [ ] 正确几何正例全部有效，已知错误反例均被正确拒绝。
- [ ] 基础能力fixture不会增加Agent端到端成功数。
- [ ] N3旧runtime消费者已经同步为显式配置/路径断言，未回退Docker/Podman支持。
