# 2026-12-12-17657d3-owen-cnc-fdm-journeys

- Codex 主审及 1 位独立上下文审查者，2026-12-12 16:33 Asia/Shanghai。结论 FAIL。只读审查，未修改业务实现与应用测试。
- main，origin/main...HEAD 均为 17657d37ef63474d41f2267e2c284c18f812522c，含工作区。开始时无暂存，194 个修改、581 个删除、48,745 个未跟踪项。[本次用户流程与证据](../../../../../docs/qa/code-review/2026-12-12-17657d3-owen-cnc-fdm-journeys.md) 记录具体位置、命令和复现条件。
- 重点域 04–08、10–15、17–19，关联 02、03、09、16、20、23、24。涉及 backend/app/agent/planner.py、workflows/agent_v2.py、services/cloud_documents.py、services/task_retry.py、services/event_relay.py、backend/sandbox/freecad_release.py、freecad_manufacturing.py 及 frontend/src/components/workspace 的发布和工程组件。

| 可复用复核方式 | 本轮观察 | 证据界限 |
| --- | --- | --- |
| V2 同时修改提案目标与建模结果，另做单项遗漏对照 | bind_acceptance_proposal 保存引文，错孔距与遗漏厚度均可进入已提交修订 | CONTRACT_ONLY 模型和视觉输入。真实工作流、FreeCAD 和数据库 |
| 同修订更换单件复核范围，重开发布包 STEP，核对 BOM 和 FCStd | DocumentReleases 与 submit_release 接受旧复核。上盖名下为底壳。显式导出范围还会影响后来加入的实例 | REAL_ACCEPTANCE 浏览器组件和程序化服务调用，真实发布产物 |
| A、B 用不同工单与参数，再恢复 A。同时比对原生值、checkpoint 和 revision_design_context | A 孔距、B 工单、空工艺可同时出现 | REAL_ACCEPTANCE 本地工作流及快照 |
| 用真实 Part::Cut 成品状态渲染面板，另对照直传成品的制造样例 | EngineeringTasks 只列中间件。FreeCAD 装配任务的 _project_task_bom 可能持续 pending，版本发布另有明细 | REAL_ACCEPTANCE 组件、内核与任务快照 |
| 同源几何比较手动和自动 DFM，切片读回层记录与材料 | 可达性未测与适合并存。手动缺桥接读数。slice_preview 接受悬空上盖，PETG 仍出 PLA 标记 | REAL_ACCEPTANCE 本地样件与文件，未实物制造 |
| 失败重试比较输入来源、请求键、任务号与任务数 | retry_input 未带回答。FeatureMeasurements 在终态失败后继续获取旧任务 | 受控服务异常和本地 Temporal 实测 |

本轮 node 前端测试 186 项、后端聚焦 pytest 305 项、支架工作流 2 项及 scripts/ci/manufacturing_use_cases.sh 均通过。命令和限制详见报告。未调用真实模型、未做指定开发板和电机实配、未运行生产验收。未将当前缺陷写入稳定知识。
