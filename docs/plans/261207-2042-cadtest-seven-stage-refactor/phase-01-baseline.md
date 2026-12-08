# P1：基线冻结与特征化回归

## 目标与前置

在改生产代码前固定可重复反例、正确模型和现有调用者。前置：用户批准总体设计；重新核对 HEAD 与工作区，不把本计划时间点视为恒定版本。

## 文件

- 新增 `backend/tests/cadtest_v2/`、`conftest.py`、`test_legacy_characterization.py`、`test_product_boundary.py`。
- 原始证据输出到独立 `docs/qa/code-review/<实施日期>-cadtest-v2-baseline/`，不覆盖既有证据。
- 读取 CURRENT_CODE_MAP 中全部消费者；复用原测试 fixture，不复制旧评分结果当新结果。

## 有序任务

- [ ] 记录 `git rev-parse HEAD`、`git diff HEAD --binary` 摘要、tracked/untracked清单；单独列出13个既有修改。敏感配置只记录变量名与是否配置，不输出凭据。
- [ ] 对照 `CURRENT_CODE_MAP.md` 搜索每个旧符号的调用者；特别补齐通用 live、历史HTML、补录CLI、Worker注册、部署.env和CI清单。
- [ ] 把N1做成隔离2D题库反例：有prompt/reference/checks的有效正例、漏prompt绑定、只改prompt、只缺reference、只缺checks。当前漏洞用严格xfail且绑定原因；新路径不能沿用xfail。
- [ ] 运行原参数化测试并生成真实JUnit；用实际CI validator验证对应必需子集，保存N2差集，不手工伪造XML。
- [ ] 重跑旧self-contained runner测试，记录N3完整路径失败；增加显式Docker/Podman路径fixture定义供P4使用。
- [ ] 将历史核心反例登记到ACCEPTANCE_MATRIX，不以旧报告结论代替执行：跨题、单位、原生、DXF、多零件、历史、迟到、镜像别名。
- [ ] 建立正常用户任务保护测试：evaluation disabled、普通observe、候选待确认、保存权限、已有工程任务不被评测自动发起、非CADTest benchmark输出不变。
- [ ] 准备小型几何fixture：合法圆、远端短线、单实体布尔历史、两个部件及总装、原生与STEP一致/不一致；生成器和期望独立记录。
- [ ] 列明真实环境可用性：Python依赖、Docker/Podman、评分镜像ID、FreeCAD、Temporal及必要对象存储；不可用项标BLOCKED，不下载或改运行环境来掩盖基线差异。

## 验证

根目录：`git diff --check`。

backend目录：

```text
python -m pytest tests/test_eval_cases.py tests/test_cad_test_self_contained.py tests/test_cad_test_review_closure.py tests/test_cadtest_live_batch_closure.py -m "not docker and not llm and not fusion_e2e" -q
python -m pytest tests/cadtest_v2/test_legacy_characterization.py tests/cadtest_v2/test_product_boundary.py -q
```

第一个命令预期保留可解释的N3失败，不可将其称为绿基线。新增特征化测试的旧漏洞允许严格xfail；正式必需CI不接纳xfail作为通过，P6前必须转成新路径的真实通过断言。

## 退出条件

- [ ] 每个已知缺陷有稳定ID、当前复现路径、预期修复行为和相邻正例。
- [ ] 明确业务保护项和不能删除的证据/权限逻辑。
- [ ] 未执行reset/revert，未修改外部题库、旧报告或生产数据。
- [ ] 环境阻断与代码失败分开记录；完成本阶段不宣称旧系统已修好。
