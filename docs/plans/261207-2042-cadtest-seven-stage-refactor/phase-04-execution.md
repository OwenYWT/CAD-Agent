# P4：业务适配、权威持久化与恢复

## 目标与前置

作为S1～S7的配套任务逐阶段实施：该阶段有观察模型后立即接入所需CLI/Worker及持久化，不等待全部P3完成。同时保留现有业务语义和旧在途请求。这里风险最高，不能只靠单元测试关闭。

## 文件

- 新增 `backend/app/evaluation/cadtest_bridge.py`、`cadtest_store.py`。
- 修改 `backend/app/evaluation/integration.py`、`cad_test_observer.py`、`store.py`、`contracts.py`，仅迁移CADTest专属责任。
- 修改 `backend/app/workflows/activities.py`、`cad_test_observation.py`、`backend/app/workers/workflow_worker.py`、`backend/app/config.py`。
- 必要的来源字段适配：`backend/app/services/durable_submission.py`、`workflow_admission.py`。
- 修改 `backend/benchmark/live.py`、`cad_test_live.py`；完整CLI展示在P5。
- 新增测试 `backend/tests/cadtest_v2/test_bridge.py`、`test_store.py`、`test_recovery.py`、`test_worker_config.py`、`test_service_observation.py`。

## 有序任务

- [ ] 实现bridge：从授权的业务来源及seal取得case/run/attempt/候选/产物事实；核验存储内容和大小，拒绝调用方自行替换expected身份。
- [ ] 将原始事件、需求/计划、几何、DFM、工程报告按可信来源适配为EvidenceRef；缺少来源不自动补成完整证据。
- [ ] 实现v2 run单事务快照：filelock、revision、原子替换、幂等回执；HTML写失败不破坏权威结果，可重新渲染。
- [ ] 写两进程并发测试：同结果幂等、不同结果conflict、临时blocked不遮蔽后续正常评分、重复tag/ID无冲突。
- [ ] 在提交前写入全体attempt与稳定幂等请求ID；崩溃恢复按现有业务任务查询，不重复调用LLM生成。
- [ ] 新观测工作流按schema和admission绑定调用；旧payload继续原语义。禁止通过未验证schema字符串逃过业务来源检查。
- [ ] 将新run评测写失败/调度失败变成evaluation_health错误并可恢复；先写补发测试，再移走activities中对新run的观测失败业务抛错。seal自身失败仍抛业务错误。
- [ ] 添加按run恢复的可信扫描：检查已提交任务及封存事实，重发缺失评分；没有权限、seal或证据时明确错误，不从任意report推导。
- [ ] 统一deadline/排队/临时状态；截止后冻结快照，迟到结果建立后续评分记录。取消顺序不应把已取消任务变成意外Temporal失败。
- [ ] 对需要确认的题只提交契约预先绑定的回答fixture；限定S1场景以预定检查点验收，完整建模场景没有答案则记录原因并有界停止。禁止自动猜载荷/孔距或接受候选。
- [ ] `cad_test_live`的补录入口只接受既定admission和封存产物，改题/改模型/改dataset直接拒绝；独立文件评分走artifact模式。
- [ ] 配置统一经Settings解析。保留现有环境键兼容与build来源，预检按实际所需能力；CLI提供可执行诊断，提示具体缺项，不只打印一个环境变量名。
- [ ] 验证新包进入后端镜像和挂载；检查普通Worker无评测数据也能启动、启用评测时Docker/Podman均走对应CLI。
- [ ] 真实Temporal控制：Worker延迟启动、重复分发、写入中断后恢复、取消到达顺序、补录先到。保留测试活动替身的层次声明。
- [ ] 至少一次真实封存产物→对象存储读取→容器评分→权威run记录的服务控制；无LLM fixture不能标成Agent能力验收。

## 验证

backend目录：

```text
python -m pytest tests/cadtest_v2/test_bridge.py tests/cadtest_v2/test_store.py tests/cadtest_v2/test_recovery.py tests/cadtest_v2/test_worker_config.py -q
python -m pytest tests/test_cad_test_attempt_receipts.py tests/test_cad_test_validation_boundaries.py tests/test_cad_test_integration.py tests/test_deploy_config.py -q
python -m pytest tests/cadtest_v2/test_service_observation.py -q
```

服务测试必须明确依赖Temporal/对象存储和隔离测试文档。若环境不满足，不能把整个阶段签成SERVICE PASS；按测试ID报告阻断。Windows Podman和Linux Docker分别保留启动/评分证据，生产用户任务不参与测试。

新增服务测试沿用现有 `CAD_TEST_TEMPORAL_TEST_TARGET` 的环境分层：未配置时可在quick backend中按固定理由skip，并在backend的allowed_skips逐ID登记；同一用例在durable-core中为必需项且配置真实服务。配置存在但连接/评分失败必须fail，不得skip。仅容器控制标记docker并加入native-runtime必需清单，避免quick backend意外要求完整容器环境。

## 退出条件

- [ ] 封存成功不被外围评分失败改成业务失败；评测自身不能因此获得通过。
- [ ] 所选尝试无静默消失；临时阻塞与终态边界清晰，进度可读。
- [ ] 同输入重复评分幂等、真实冲突拒绝；同模型在新评测器下重评分保持独立记录。
- [ ] 旧在途工作流有兼容路径，新run不写两套权威结果。
- [ ] 不自动提交候选、不触发额外FEA/CAM/发布来补Agent的缺失动作。
