# 设计与统一契约

## 1. 责任边界

新内核放在 `backend/cadtest/`，仅依赖 Python 标准库和项目已有 Pydantic。它不导入 `app`、`benchmark`、数据库、Temporal 或容器工具。CLI 和 Worker 通过适配层调用内核；几何执行器仍保留在 `backend/benchmark/cad_test_engine/`，本次不机械搬迁 CAD 算法。

```text
原始题库 → 只读导入与验证 → CaseContract / DatasetSnapshot
                                  ↓
CLI → 预分配 RunManifest → 现有 Agent 提交与业务工作流
                                  ↓
                         业务事实、封存产物、原始执行记录
                                  ↓
                      适配层核验来源并运行适用验证器
                                  ↓
                    七阶段观察值 → 统一裁决 → 原子持久化
                                  ↓
                        JSON / HTML / 指标 / 比较
```

裁决只依赖经过边界核验的契约和观察值；不接受任意调用方给出的权威 `passed`。报告可离线查看，但哈希只检测内容一致性，不等于数字签名或来源认证。正式评分信任边界仍是受控目录、业务封存、权限校验和可信 Worker；不宣称能抵抗拥有这些写权限的攻击者。

## 2. 模块与公共数据结构

以下均为计划新增，字段与规则在 P2 用模型验证和契约测试锁定。

| 模块 | 职责 |
| --- | --- |
| `backend/cadtest/contracts.py` | CaseContract、StageRequirement、RunManifest、AttemptRecord、EvidenceRef、CheckObservation、StageResult、RunReport、GatePolicy；严格字段、有限数值、枚举与模式验证 |
| `backend/cadtest/identity.py` | 规范序列化、内容摘要、路径限制、输入身份；无文件写入 |
| `backend/cadtest/admission.py` | 完整准入与快照校验；输出可提交契约及缺口原因 |
| `backend/cadtest/migration.py` | 旧题库只读转换；保留审定等级和缺项，不批准题目 |
| `backend/cadtest/verdicts.py` | 检查→阶段→尝试的唯一裁决与允许状态迁移 |
| `backend/cadtest/aggregate.py` | 唯一分母、覆盖率、失败分类和重复尝试统计 |
| `backend/cadtest/comparison.py` | 比较身份、实验变量、质量门禁；不重新判断 CAD 几何 |
| `backend/cadtest/stages/` | `requirements.py`、`modeling.py`、`assembly.py`、`engineering.py`、`manufacturing.py`、`drawings.py`、`delivery.py`；只检查适用的观测事实 |
| `backend/app/evaluation/cadtest_bridge.py` | 业务来源、权限、候选封存、事件和工程记录转为可信 EvidenceRef |
| `backend/app/evaluation/cadtest_store.py` | 版本化权威结果、锁、原子替换、重试归并与恢复；复用现有 filelock 模式 |

不创建通用插件系统。七个阶段 ID 固定，验证器以明确 registry 映射；新增检查类型需模型与测试同步，不允许任意 Python 代码随题库执行。

### CaseContract

字段：`schema_version`、`case_id`、`modeling_route`、`prompt`、`attachments`、`units`、`requirements`、`stage_requirements`、`reference_policy`、`review_provenance`、`content_digest`、`case_digest`。

- `units` 包含源单位到毫米的换算、坐标/对齐政策；禁止 NaN/Infinity、布尔伪装数字、非正比例。
- 每个 requirement 有稳定 ID、阶段、类型、独立期望值/真值来源、容差、所需 check IDs。不得由本次生成的设计简报反向定义正确答案。
- `stage_requirements` 始终有 S1～S7，各自为 required、diagnostic、not_applicable，并附合同理由。
- `reference_policy` 只使用明确的参考等价或不变量模式，不对开放设计题默认套 exact-reference。
- 交互题包含预先批准的回答fixture和目标检查点：例如只验收S1识别缺项的题，可以以可信“等待补充”事件完成该限定场景；完整建模题不能据此算建模通过。未提供回答时不由harness猜参数，按配置期限记录未完成原因。业务候选接受仍不自动执行。
- `content_digest` 覆盖所有语义输入、必需文件及阶段政策但不含审定记录；审定绑定这个摘要。`case_digest` 再覆盖审定记录及其绑定，避免摘要循环。
- 2D/3D 均必须绑定非空题面。参考、checks、单位、要求、审定或评分政策变化，都产生新身份。
- 目录越界、重复 ID、重复 JSON 键、未知必需检查、缺摘要登记、缺文件或文件改变均拒绝准入。原始题库不可在提交后继续作为可变读源。
- 对已经存在但无本机验证器的已知要求允许描述，标记能力缺口；对拼写错误/未知要求类型报配置错误，防止静默降级。

### DatasetSnapshot 与 RunManifest

DatasetSnapshot 固定所有 case_digest、题库政策版本与来源。RunManifest 固定选中 case、repeat、预分配 attempt IDs、执行模式、超时、评测器版本和运行配置；正式发布比较还要在运行前绑定 GatePolicy 摘要和允许变化的实验轴。

- `mode=agent_live`：生产 Agent 实际产生证据；不能由 harness 补做工程任务后声称 Agent 完成。
- `mode=capability`：使用显式 fixture 调用已有基础能力，无 LLM；成绩与 agent_live 分开。
- `mode=artifact`：验证明确指定的外部产物；不具有生产 workflow 来源，不允许附着成该 workflow 的结果。
- 一个选中 case/repeat 对应一个 attempt ID，评分基础设施重试不增加模型尝试数。
- 生成器身份与评测器身份分开：生成代码/模型版本可作为实验变量；评测器代码摘要、评分镜像不可变 ID、单位与政策必须固定。
- 镜像 tag 先解析成 ID；tag 只保留作展示，不能造成两次相同评分互相冲突。
- source/build ID 保留用于部署路由与来源校验，但不能作为唯一的评分政策身份。

### EvidenceRef 与检查观察

EvidenceRef 至少保存来源类别、业务 workflow、候选/修订、对象或产物、内容 SHA-256、大小、执行器版本、原始记录位置、生成动作 ID。缺少可信来源的历史内容可展示为诊断，不能自动晋级。

CheckObservation 保存 check ID、requirement ID、观察值与单位、适用范围、工具执行状态/退出码、所引用的 EvidenceRefs。数据形状与容差来源必须明确；工具自报 pass 不是独立期望值。

检查过程可以重新测量候选，但测量用例、目标和期望必须来自可信契约。测试程序重新测量出的正确结果不能证明 Agent 曾主动执行对应步骤。

## 3. 状态和结果规则

### 阶段结果

字段分离：

- `requirement_level`：required / diagnostic / not_applicable，仅来自准入契约。
- `execution_status`：not_started / running / completed / error / cancelled / unsupported。
- `verdict`：passed / failed / undetermined。
- `reason_code`、`checks`、`evidence_refs`、`subject_digest`、`assessment_origin`（agent / harness / fixture）。

不适用阶段保留 `not_started + undetermined + not_applicable_by_contract`，展示 N/A，不计分。不得由于工具不可用或上游失败把 required 改成 N/A。

`completed` 表示检查已完成，不保证被检查的产品动作成功。例如在封存后的完整事件中确认应执行动作未执行，可以形成 `failed / required_action_missing`；若事件本身丢失则只能 `undetermined / evidence_missing`。

### 尝试终态

尝试生命周期为 planned→submitted→collecting→evaluating→finalized；终态下保存每阶段的执行情况及以下 overall 分类：

| overall | 条件 |
| --- | --- |
| passed | 所有 required 要求通过，身份和运行证据有效 |
| failed | 有可信证据证明产品未满足必需要求，包括生成失败或必须执行的动作缺失；保留其他阶段缺口 |
| inconclusive | 必需证据不足、基础设施错误、评测器不支持或冲突，且不足以给出可信完整结论 |
| cancelled | 本次请求取消并完成终态记录 |

另外保存 `integrity_status` 和 `evaluation_health`，避免一个已知产品失败掩盖同时存在的评分故障。发布 gate 检查这些字段，不只检查 overall。

生成失败可形成合法产品失败，后续阶段标注 `upstream_product_failure`；无需伪造几何已评分。基础设施/证据问题不能伪装成模型失败。

同一 evaluation key 的重复回执幂等；不同结果互相冲突时记录 conflict，不先到者获胜。key 包含 attempt、case_digest、候选产物集合和 evaluator_digest，不含 tag/时间戳。独立的重评分建立新 evaluation ID，保留原终态；不静默改写旧报告。

### 超时、迟到与恢复

- 暂时缺 Worker 或评分排队是非终态；用户可见进度、最后活动与剩余期限。
- 达到截止时间才冻结 `inconclusive / evaluation_timeout`，迟到结果存入后续修订/独立重评分，不能覆盖当时的快照。
- submit 前持久化计划和稳定请求 ID；恢复时按该 ID 查询原任务，不再次生成模型。
- 取消在排队、执行和评分阶段均可记录。评测取消不改写已经封存的业务候选。

## 4. 七阶段并非单线依赖

S1→S2；S3/S4/S5 按题目条件依赖 S2；S6 依赖最终模型；S7 验证必需产物和被要求的报告。无要求的阶段显示 N/A，有要求但未支持的阶段显示缺口。

模型修改后，绑定旧 subject_digest 的 S2～S7 几何相关证据不得复用；修改了载荷或材料时相关 S4 及交付声明失效。首版采取保守失效规则，不做增量依赖优化。S1 只在其依据摘要保持不变时复用。

装配间隙、DFM、FEA 不因共用一个数值工具而自动获得相同语义。例如“没有交叠体积”不能推导“螺钉可安装”，力学求解成功不能推导强度合格。

## 5. 执行与存储

首版保持当前 Temporal 与共享文件根；不新增服务。文件系统必须支持项目现用 FileLock 和原子替换；分布式对象存储直接写文件锁不在范围内。

每个 run 的权威 `run.json` 包含 manifest、attempts、评分回执和 revision；锁住 run 后用临时文件+原子替换写一次完整快照。原始大文件单独保存并以摘要引用。HTML/CSV/JSONL 都是可重建投影，不作为等待终态或身份检查的数据源。

最多百题规模先用完整快照，避免同时引入事件溯源数据库。不同 run 独立锁。恢复检测半写投影与孤立输出；只有通过事务保存的权威状态生效。

沿用 `CadTestObservationWorkflow`；新旧请求按不可变 schema 路由，旧历史保持原 activity 名称和有效语义直至排空。新 run 的 schema 及 admission digest 由受控提交侧传入，调用方不能只加 `schema_version` 就绕过旧安全规则。

业务活动采集失败/评分分发失败归入评测健康状态；新 run 不因外围评分异常改变已经成功的 seal 业务结果。业务权限、封存本身、产物存储失败仍按原业务合同失败。独立恢复器用可信业务事实修复漏发，未恢复前不能获得评测通过。

基础能力测试若需要已提交模型，使用隔离 fixture/既有授权测试文档。agent_live 不替用户提交候选，未发生工程任务必须如实记录。

## 6. 指标、比较与退出码

主指标始终附分子/分母：

- 端到端成功率：overall=passed / 全部选中尝试 N。
- 终态记录率：finalized / N；包含失败、取消和 inconclusive，不能叫评分覆盖率。
- 各阶段判定覆盖率：有 passed/failed 判断的适用尝试 / 该阶段全部适用尝试。
- 各阶段条件通过率：passed / (passed+failed)，分母 0 显示 null/不可用。
- 生成/几何成功率单独定义，不拿整个阶段综合结论冒充几何测量结果。
- 原 pass@k/pass^k 先保留为明确标注的辅助指标：同一题固定 k 个模型尝试，基础设施重试不是额外样本；不完整样本不计算有偏估计。

6 次中 4 次通过、2 次无法评分：端到端 4/6，终态率若全记录则 6/6，相关评分覆盖 4/6，条件通过 4/4。HTML 与 JSON 必须完全同源。

比较固定 schema、dataset_digest、选题与重复次数、模式、阶段政策、评分器身份、评测环境兼容性。模型/提示词/生成代码是显式声明的实验变量；未声明的差异不比较。跨题库仅可做描述性汇总，不输出发布 PASS。

质量阈值属于独立 GatePolicy，正式运行前确定并绑定摘要；gate命令传入政策必须与manifest一致，不能看到成绩后更换阈值再声称正式发布通过。未预绑定政策的运行仍可查看和探索性比较，但没有正式发布资格。默认要求完整可追溯记录、无身份/证据冲突、无必需能力缺口和评分设施错误；产品正常失败允许计入固定分母，再按预定质量阈值判断。不把“每题全通过”作为唯一合法验收条件。

新 CLI 约定：`live`/`capability` 的 exit 0 表示所有尝试可靠终结、没有基础设施或证据完整性错误，允许产品失败；exit 1 表示运行不完整/评测异常，exit 2 表示参数或准入无效，取消使用 130。`score`/`gate` 的 exit 0 仅表示其明确质量判定通过，exit 1 表示失败/未满足门禁，exit 2 表示输入无效。输出必须同时给命令状态和质量结论，不能只输出 pass。

## 7. 历史、语义审定和退役

- v1 报告只读渲染，显著标注版本与旧口径；不猜测缺失 source 字段，不参与 v2 gate。
- v1 题库导入生成 v2 包，外部原文件不变；旧批准只有在全部语义内容和规则绑定可验证时才保留批准含义，否则 pending/test_only。导入器不能签发新的人工批准。
- reference-only 诊断允许在 test_only 中运行，用于测试评分器；结果不能被命名为完整题意通过，也不能进入正式基线。
- 现有 semantic_review/reference_contract 的完整性约束迁入统一准入，不删除语义覆盖检查、不默认全题 fixed_reference。
- P6 完成后旧写路径关闭，旧渲染器隔离；兼容 helper 在消费者迁移且无在途使用后删除。迁移不是永久双裁决。
