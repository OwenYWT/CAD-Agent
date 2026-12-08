# P6：CI、切换与旧写路径退役

## 目标与前置

P1～P5退出条件达成后，完成默认入口切换、消费者回归和旧责任删除。新版验收不是“相关pytest绿了”，还需要真实JUnit与原生控制消费成功。

## 文件

- 修改 `docs/architecture/ci-tests.json`、`modules.json`、`scripts/ci/native_contracts.sh`、`backend/tests/cad_test_semantic_controls.py`、`cad_test_native_controls.py`。
- 新增 `scripts/ci/require_cadtest_controls.py`、`scripts/ci/cadtest-controls.json`、`scripts/ci/tests/test_cadtest_controls.py`。
- 修改 `scripts/ci/run.sh` 的durable-core/native-runtime选择，使新增真实服务和容器控制在对应现有作业成为必需项；不把依赖外部服务的控制直接塞入无服务的quick backend。
- 新增 `backend/tests/cadtest_v2/test_no_legacy_writers.py`、`test_end_to_end.py`。
- 根据CURRENT_CODE_MAP收缩旧cad_test_gate、cad_test_evidence及integration写入口；移除已无消费者的helper。
- 同步 `backend/benchmark/README.md`、`backend/.env.example`；必要时修改 `docker-compose.yml`、`deploy/acceptance/compose.yml`、`deploy/tencent/compose.yml` 和后端镜像COPY，范围限已确认依赖。

## 有序任务

- [ ] 为所有新增参数化用例配置稳定显式ID；N2中原runtime参数也迁移稳定ID并更新清单。
- [ ] 用 `scripts.ci.pytest_contract` 生成真实JUnit，校验新增/受改动文件的必需子集；再跑完整backend gate。不得从实际收集结果自动覆盖必需清单来消除missing。
- [ ] 检查quick backend的有限allowed_skips与durable-core的必需IDs成对登记：服务测试在core不能skip；真实容器用例进入native-runtime，两个suite不靠删除节点消除失败。
- [ ] 原生CADTest控制输出版本化JSON，每个控制有稳定ID、输入摘要、实际/期望、执行成功证据；stdout marker仅用于发现报告，不是唯一通过依据。
- [ ] checked-in控制清单独立列明必需IDs；校验器拒绝缺ID、重复、跳过、未知schema、错误预期和截断输出。增加控制应同步清单，不依赖13/37等魔法数字。
- [ ] 新版控制校验器不能只相信`matches=true`，核对该control的预期结果与实际字段；运行失败/原生异常仍失败。
- [ ] 用同一组固定产物对比v1/v2；分别记录预期变化（补洞、口径改变）与非预期变化，后者逐项解决。
- [ ] 对仍在运行的旧observation任务做清点与排空，保持必要旧worker/handler。无在途旧payload后关闭旧新建写入口；只读legacy不再调用旧归并裁决。
- [ ] 切换默认CLI/Worker入口至v2，每个新run只写v2权威快照；普通live报告仅引用，不保存第二份可独立裁决的CADTest成绩。
- [ ] 搜索旧调用者：`normalize_cad_test_result`、`merge_cad_test_attempt`、`cad_test_delivery_passed`、`current_model_verdict`。v2生产链不得再引用；历史只读/旧在途适配必须列白名单与退役理由。
- [ ] 删除重复实现测试前，将其有效反例映射到新稳定ID；业务保护、语义覆盖、身份和几何负控不得删除。
- [ ] 验证普通Worker、observe用户任务、非CADTest benchmark、正常取消、候选审查、工程任务、导出均保持原行为。
- [ ] 运行独立真实服务/容器控制；如已配置并授权真实LLM，使用少量固定题作agent_live冒烟，单独报告费用/样本范围。没有真实LLM证据不得宣称Agent能力成功。
- [ ] 输出最终关闭报告：矩阵逐项PASS/FAIL/BLOCKED、剩余产品能力缺口、旧入口退役结果、环境覆盖；记录实际评测范围而非写“100题基线通过”。

## 验证

根目录：

```text
git diff --check
python scripts/architecture/check_boundaries.py
python scripts/ci/check_policy.py
python .agents/skills/cad-agent-review/scripts/validate_feature_map.py
python -m pytest scripts/ci/tests/test_cadtest_controls.py scripts/ci/tests/test_test_report.py -q
bash scripts/ci/run.sh quick backend
```

backend目录：

```text
python -m pytest tests/cadtest_v2 -m "not docker and not llm and not fusion_e2e" -q
python -m pytest tests/cadtest_v2/test_runtime_controls.py -m docker -q
python -m pytest tests/cadtest_v2/test_service_observation.py -q
```

最后按现有CI环境运行 `scripts/ci/native_contracts.sh`；实际调用参数沿用当前CI文件中声明的环境，不臆造一个能通过的镜像标签。Windows无可用bash时在Linux CI跑，明确记录本地未执行，不使用后续成功命令掩盖bash失败。

需要逐项检查 `backend` 必需JUnit门禁及原生control IDs校验的退出码。pytest全绿但门禁拒绝仍是FAIL。

## 退出条件

- [ ] 全部ACCEPTANCE_MATRIX必需项有证据；不能把缺失环境伪装成PASS。
- [ ] N1/N2/N3新路径关闭，相邻正例通过，当前未提交改动被有序整合。
- [ ] 新run无旧写裁决链，旧在途历史兼容已有实际排空记录。
- [ ] 稳定模块边界、配置示例和必需测试清单同步。
- [ ] 没有提高Agent业务能力作为本次完成前提；已知缺能力在报告中准确显示。

## 回滚策略

保留切换前的部署配置和schema路由用于排空旧任务，但不把v2失败结果转换成v1通过。若切换发现不可接受回归，停止新增评测run并保留现有证据；普通Agent业务保持运行。只有在明确问题和安全条件后再决定修复或回退评测部署，不自动reset工作区或将未通过验收的旧系统作为可信门禁。
