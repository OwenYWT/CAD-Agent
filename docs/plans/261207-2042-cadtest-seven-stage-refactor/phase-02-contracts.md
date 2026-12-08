# P2：统一契约、身份和裁决

## 目标与前置

P1完成后，建立不依赖业务框架的可信内核，先解决统一语义，再接容器或工作流。

实施分两批：开始S1前只完成严格类型、阶段ID/状态、题面与单位身份、可信来源接口、S1所需准入和裁决。复杂产物封存/镜像身份随S2、工程条件随S4按需补齐，并重验公共规则。本文件剩余任务随S1～S7落实，不得以“公共内核”为名先建设完整平台；P2全部任务最终仍必须完成。

## 文件

- 新增 `backend/cadtest/__init__.py`、`contracts.py`、`identity.py`、`admission.py`、`migration.py`、`verdicts.py`。
- 新增 `backend/tests/cadtest_v2/test_contracts.py`、`test_admission.py`、`test_migration.py`、`test_verdicts.py`。
- 修改 `docs/architecture/modules.json` 注册新包和纯内核依赖边界。
- 暂不切换旧CLI和Worker，旧engine只作转换适配输入。

## 有序任务

- [ ] 按DESIGN定义严格Pydantic模型；禁止extra字段、非有限数值、隐式枚举和bool当scale。case必须完整声明S1～S7。
- [ ] 编写准入失败测试，再实现统一规范序列化、路径约束和双层content/case摘要；审定绑定不形成循环。
- [ ] 从文件角色推导必需绑定集合；2D/3D均包括题面、元信息、单位、checks、对应reference及引用资料，不能只枚举调用方给出的file_hashes。
- [ ] 对重复JSON键、重复case/check ID、路径穿越、未知必需检查、空真值、失效审定建立负控。
- [ ] 构建只读输入快照：复制到受控评测包时再次核验摘要，加载后只读该包；worker消费前复核，不继续读取外部可变目录。
- [ ] 写旧题库转换器：输出每题阶段覆盖、缺项和审定等级；既有test_only始终test_only，单位变化使旧批准失效；不修改源case.json。
- [ ] 将 `fixed_reference` 与 `invariant_checks` 显式映射到requirement覆盖；只检查部分几何时不能自动覆盖所有题意要求。
- [ ] 定义RunManifest/AttemptRecord，预分配case×repeat全体ID；能力模式、artifact模式、agent_live不可混用。
- [ ] 用表驱动测试锁定阶段组合和overall分类：生成失败、工具错误、unsupported、N/A、证据缺失、冲突、取消、产品失败伴随评分故障。
- [ ] 实现唯一verdicts；几何observations与业务动作事实分开，不能通过一个scorer passed字段创建可信结果。
- [ ] 将期望产物摘要作为可信Admission/Seal输入，不接受待评分文件自身生成expected hash；单独artifact模式不得获得agent_live来源。
- [ ] 导入现有题库作只读清点；输出题数、各阶段范围、正式/实验资格，记录缺项，不以“100题全部可评分”为强制目标。

## 验证

backend目录：

```text
python -m pytest tests/cadtest_v2/test_contracts.py tests/cadtest_v2/test_admission.py tests/cadtest_v2/test_migration.py tests/cadtest_v2/test_verdicts.py -q
python -m pytest tests/test_cad_test_semantic_admission.py tests/test_step_reference_contract.py -q
```

根目录：`python scripts/architecture/check_boundaries.py`。

新增关键节点包括 `test_2d_prompt_binding_is_mandatory`、`test_scale_change_invalidates_approval`、`test_candidate_cannot_define_expected_hash`、`test_test_only_cannot_become_release_eligible`、`test_missing_stage_cannot_become_not_applicable`；参数化必须显式稳定IDs。

## 退出条件

- [ ] N1在新准入必然拒绝，完整2D/3D正例仍通过。
- [ ] 全部身份/审定/覆盖负控通过；内核无app/benchmark/Temporal导入。
- [ ] 不需要任何真实容器即可验证所有状态和准入规则。
- [ ] 外部题库摘要前后不变；不存在新自动人工批准记录。
