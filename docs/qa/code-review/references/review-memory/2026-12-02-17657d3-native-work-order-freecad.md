# FreeCAD 候选续改与单零件交付

审阅人 Codex，编号 `native-work-order-freecad`，时间 2026-12-02T01:41+08:00。范围为 `17657d37ef63474d41f2267e2c284c18f812522c` 加本地工作树。登记功能域 08、14、15、19 和 24。

- `services/artifact_commit.py::seal_agent_candidate` 验收续改时，读取通过准入检查的源候选状态。提交仍使用分支基线和代次。产品浏览器实测前候选 6 mm、后候选 7 mm，验收摘要分别与两个实际状态文件匹配。图纸及工单约定沿相同原生来源传递。
- `sandbox/freecad_scene.py::component_shapes` 的最终实体范围决定导出和原生 BOM。布尔工具体一并导出会把通孔填回，实体数量与交付语义都会变化。工单的独立接收端应重开 FCStd/STEP，核对孔面、体积和表达式联动。
- `components/VersionHistoryPanel.tsx` 的异步历史读取在用户关闭面板后仍须完成已发起的恢复动作。`EngineeringWorkspace.tsx` 在写入前检查当前用户、会话、面板和运行状态。浏览器已验证从历史恢复后旧修订保持可读。
- 本地 `browser`、`lifecycle`、持久工作流 223 项、原生运行时 16 项、独立几何基准 39 项均通过。证据类型涵盖契约、真实服务、真实内核与实际浏览器。真实客户工时、生产交付和付费自然语言模型均未取证。

完整变更路径、命令、运行边界和结果见[本轮审阅报告](../../../../../docs/qa/code-review/2026-12-02-17657d3-native-work-order-freecad.md)。
