# CADTest 可信评测验收矩阵

> 本文是持续维护的验收规范，不是一份“当前全部通过”的报告。任何通过结论必须引用逐项执行记录，不能引用聊天承诺或仅引用本文。

- 规范版本：1.0；建立日期：2026-12-01；维护位置：本文件，禁止在各 Agent 目录复制一套。
- 初始代码基线：`df20e3c5a63b0af07102da70f5499e8e2a243f06`。本次只整理文档，没有修复或重新执行业务验收。
- 范围：本轮开发历次暴露的 CADTest 身份、题库语义、几何、交付、异步观测、汇总、兼容性和验收方法问题；不是全产品安全审计。
- 入口：[审查使用说明](USAGE.md)；上位流程：[共享 review Skill](../../../.agents/skills/cad-agent-review/SKILL.md)；执行记录：[模板](templates/cadtest-acceptance-run.md)。本文是该流程的 CADTest 专项补充，不替代共享功能映射和不变量。
- **初始结论：不能据此批准合并。** 六项反例有本地复核报告支持，另有最新报告中的未评分分母污染问题需要纳入验收。旧报告中的闭环措辞不覆盖这些反例。

## 1. 怎样使用和抽查

1. 固定待验提交、工作树和运行镜像；复制执行模板到新的日期目录，填入适用 ID、负责人、测试命令和所需证据层。先确定范围，再运行。
2. 根据第 4 节的固定 ID 选择正例、负例、等价变形和时序组合。表内测试文件只是入口，不保证已有断言覆盖整行；缺少控制必须明确写出。
3. 执行并保留输入、原始输出、退出码、原生测量、服务状态及报告快照；逐个检查第 3 节的结果出口。不得把消费者检查省略成“scorer 已通过”。
4. 每个 ID 单独签署结果。必需控制中任何一个失败，该 ID 为 FAIL；缺真实运行证据则为 BLOCKED 或 NOT_RUN，不能写 PASS。
5. 按第 8 节判定合并。用户可从任意 ID 抽查：找到输入 → 重放命令 → 看独立预期 → 对照所有出口 → 核对证据版本。

**抽查失败判据**：找不到控制输入/命令/原始输出；只贴 pytest 数量；用 Mock 冒充真实服务；成功来自另一版本；负例没有运行；漏检某一结果出口；缺项却写通过。任何一项都意味着该行尚未闭环。

### 1.1 状态和证据不能混写

| 字段 | 允许值及含义 |
| --- | --- |
| 初始登记状态 | OPEN：基线缺陷有复核支持；OPEN-REPORT：本地审查报告已指出，但本次文档整理未独立复验；REVERIFY：历史问题/约束，需要对待验版本确认，**不表示现在仍有 bug，也不表示已通过** |
| 本次执行状态 | PASS、FAIL、BLOCKED、NOT_RUN、N/A。N/A 必须有明确范围依据和复核人；不能用来排除已知缺陷 |
| 证据层 | LOGIC：函数/替身；SERVICE：真实服务交互；RUNTIME：真实 CAD/容器；PRODUCT：正式入口到落盘、展示、退出码。必须列出被替换的组件 |
| 证据时效 | HISTORICAL：旧记录；CURRENT：绑定本次代码、输入、配置和运行身份。日期新不等于代码新 |

`SKIPPED`/`deselected` 测试不是 PASS；一个函数通过不等于整行通过；某层通过不能抵消另一层失败。已确认假通过/假失败属于 FAIL，不能包装成 PASS_WITH_LIMITATIONS。

### 1.2 需要分别回答的三个问题

- **流程可信**：正确身份、正确文件、真实执行，失败/取消/未评分不会被统计为成功，任何出口对同一事实解释一致。
- **真值可信**：题面、单位、坐标、参考模型、检查项和人工审定绑定且语义完整。不因题库“官方”或参考模型自测通过就默认可信。
- **模型能力**：在前两项成立的已审定集合上统计成功率。模型可以生成失败，这不自动说明评分器有 bug；未评分也不是几何错误。

通过几个 case 不证明流程可信；全部 100 题通过也不证明能拒绝错误模型。流程验收不要求模型 100% 成功，但正式宣称某集合准确率，必须说明该集合的审定覆盖、评分覆盖、失败与缺失口径。

## 2. 历史证据索引和已知缺口

下列来源用于追溯“为什么要这一项”，不是当前 PASS 凭证。用户给出的外部仓库记录没有在此冒充已读取；有本地独立复验时优先列本地记录。

| 来源 | 历史内容及本地入口 |
| --- | --- |
| H01 | [11-24 报告分析](2026-11-24-99d8d52-codex-cadtest-report-045130.md)、[更正](2026-11-24-99d8d52-codex-cadtest-report-corrections.md)：早期生成性能、报告口径；需求校验异常另见用户提供的运行日志，不能据此认定当前仍未修复 |
| H02 | [11-26 自审](2026-11-26-137a04a-codex-pr27-self-review.md)：跨题绑定、2D/装配、历史 Body、原生失败传播 |
| H03 | [11-26 当前审查](2026-11-26-4eca9ae-codex-current-review.md)、[复核](2026-11-26-4eca9ae-codex-review-audit.md)：证据矛盾、未验证题库摘要、仅日志记录失败 |
| H04 | [11-27 反例验证](2026-11-27-20ea31b-codex-cadtest-findings-validation.md)、[当前审查复核](2026-11-27-20ea31b-codex-current-rereview-audit.md)：补录旁路、unknown 退出 0、DXF 可读即通过、质量投影丢失 |
| H05 | [11-27 十次失败分析](2026-11-27-20ea31b-codex-cadtest-live-run-ad60becd.md)、[外部再审](2026-11-27-20ea31b-codex-pr27-external-recheck.md)：缺 FCStd、等待期限、Worker 配置、非评测回归 |
| H06 | [11-29 五项复核](2026-11-29-07cbe8b-codex-pr27-validation-audit.md)：业务终态、生产者构建、补录覆盖、并发丢更新、DXF 表示差异 |
| H07 | [回执与恢复缺陷](2026-11-29-07cbe8b-codex-closure-integrity-rereview.md)、[后续复验](2026-11-29-07cbe8b-codex-receipt-recovery-rereview.md)：错误补录读取旧成功、临时 blocked 阻止评分 |
| H08 | [语义覆盖缺陷](2026-11-29-07cbe8b-codex-semantic-coverage-rereview.md)：位置、独立尺寸、偏移量遗漏 |
| H09 | [参考策略缺陷](2026-11-29-07cbe8b-codex-reference-policy-rereview.md)：参考违反题面、合法姿态误杀、圆柱 STL 误杀 |
| H10 | [语义准入与表面缺陷](2026-11-29-07cbe8b-codex-semantic-admission-rereview.md)、[边界再审](2026-11-29-07cbe8b-codex-boundary-rereview.md)：STL 内部凹孔、多孔/多凹槽漏检、旧测试强迫未审定题通过 |
| H11 | [12-01 六项复验及撤回结论](2026-12-01-df20e3c-codex-six-findings-verification.md)：单位、历史报告、提前结束、取消时序、短线、镜像别名 |
| H12 | [12-01 live 可信性审查](2026-12-01-cadtest-live-trust-review.md)：无 Worker、零执行却统计为十次已评分。区分基础设施不可用和汇总逻辑缺陷 |
| H13 | [历史故障控制](2026-11-29-codex-fault-closure/RESULT.md)、[已审定子集控制](2026-11-29-codex-reviewed-subset-closure/RESULT.md)、[终态修复审查](2026-11-29-07cbe8b-codex-terminal-fix-closure.md)：真实服务/几何证据仍需逐项核对断言 |
| H14 | 用户提供的 CI 日志：新增 evaluation 文件 ownership 未登记；`source_metadata={}` 使精确参数契约失败；deploy backend 退出 1、清理日志遮蔽原因。属于可复现回归类别，不能把 traceback 包装层当最终根因 |

### 2.1 初始未闭环清单

| ID | 基线状态 | 已有证据 / 还不能声称什么 |
| --- | --- | --- |
| EVAL-06 | OPEN / P1 | H11 已用真实 CadQuery 与 production scorer 做单位四格控制；仅逻辑测试通过不足以关闭 |
| EVAL-29 | OPEN / P2 | H11 实际 HTML 门禁与 metrics 控制；仍需修复后检查所有汇总出口 |
| EVAL-23 | OPEN / P2 | H11 真实文件与生产等待函数复现提前返回；不是本轮完整 Worker 复验 |
| EVAL-22 | OPEN / P2 | H11 控制流复现；H13 历史两条取消记录的 Temporal 终态不同。需要新版本真实服务时序控制 |
| EVAL-20 | OPEN / P2 | H11 真实 DXF 短线控制；需同时保留等价画法正例 |
| EVAL-05 | OPEN / P2 | H11 镜像 inspect 和生产 merge 控制；两者不是完整双名称评分链，需补正式入口验证 |
| EVAL-30 | OPEN-REPORT / H12 标为 P1 | 本地报告指出十条 unavailable 被计 scored；本次未重跑，不能遗漏或当作已关闭 |

其余行初始均为 REVERIFY。本次不把历史“closed”批量搬成 PASS。此表只更新问题登记状态；每次运行结果必须追加到独立记录，保留历史。

## 3. 统一裁决和必须核对的出口

### 3.1 权威链

```text
题面/审定输入与版本 → 提交准入 → 实际生成 Worker → candidate/revision 封存
→ 对象存储下载与独立摘要 → scorer 与 native verifier → 本次回执
→ canonical 成绩/观测生命周期 → 批量快照 → JSON/JSONL/HTML/指标/退出码
                         ↘ DB 业务终态 / Temporal history / 调用方结果
```

任何下游不能自己补写上游缺失的权威身份。实际摘要可以从待测文件计算，**预期摘要不得再从同一待测文件推导**。评分者不能代替生成者签署构建身份；新合同哈希不能代替新人工批准。

### 3.2 出口代号

| 代号 | 必须直接核对的对象 |
| --- | --- |
| O1 | scorer/native 原始 JSON、stdout/stderr、实际进程退出码、测量值、开始/结束时间 |
| O2 | admission、seal、对象摘要、producer/evaluator 身份、每次 attach receipt、canonical score 与审核事件 |
| O3 | DB/task 终态、Live report、timeline、`quality_matrix.cad_test`、观测是否仍在运行 |
| O4 | `results.jsonl`、批量 `report.json` 的逐行结果和汇总、生成 HTML、旧报告重新渲染 |
| O5 | 单次评分 CLI、补录 CLI、批量 CLI 的输出与退出码；不要只看最后一条 stdout |
| O6 | Temporal describe/history、工作流返回值或 `handle.result()` 异常、实际 poller/build 信息 |

各行注明需要哪些出口；没有使用某出口必须解释。正式链路检查不得用手工编造的 passed JSON 代替 scorer/native 真执行；编造输入只能标为 LOGIC 控制。

### 3.3 判定口径

| 情形 | 必须成立的口径 |
| --- | --- |
| 全部必需证据通过且任务成功 | final 可通过；CLI 成功；各投影一致 |
| 已真实评分，几何错误 | model 失败；若交付内部一致，delivery 可以通过；final 失败，不能混淆两个指标 |
| 模型几何通过，原生交付失败 | model 可保留真实分数；delivery/final 失败；要求完整交付的 CLI 非零 |
| 任务失败/取消但存在旧几何成功 | final 不通过；保留旧测量但不能当作任务成功 |
| 无 Worker/无证据/未审定/评分器错误 | unavailable、blocked 或 error 等明确原因；不是 model=false 的替身；不得计入“已评分几何失败”分母 |
| 暂时缺 seal/评分排队 | 明确 pending/retryable；继续等到已定义评分终态或期限，不把一次补录诊断当成 canonical 最终结果 |
| 必需评分超时 | 非成功并保留超时阶段、观测身份；迟到结果通过新版本快照/重汇总呈现，不悄悄改旧报告 |
| 缺来源的旧报告 | 可展示历史记录，但未迁移验证前不计入新版可信成绩；缺字段不能放宽门禁 |

`blocked` 这个词本身不足以判断临时还是永久；需要原因、观测生命周期和重试/终结依据。定义新状态时必须同时检查所有消费者。

### 3.4 指标的人工核算合同

以一次固定批次快照为单位，先按准入身份去重，不能把同一次补录重试算作新的模型生成。必须分别给出计划run数、已产生行数、实际执行数、有效已评分数和模型通过数；缺行不能从覆盖率分母中消失。

| 指标 | 核算规则 |
| --- | --- |
| 有效已评分 | 真实评分完成，来源/真值/版本证据满足该指标合同；原始`model_verdict`是布尔值本身不够 |
| 单题模型pass@1 | 该题有效模型通过数 / 该题有效已评分数；分母为0时为不可用，不填0或1 |
| 跨题模型pass@1 | 当前metrics使用单题均值的宏平均；必须排除无有效评分的题并同时展示缺失题数。若展示按run加权的微平均，必须另命名，不混用 |
| 模型pass@k / pass^k | 当前代码分别表示重复样本至少一次通过 / 全部通过，不是通用组合估计公式。注明实际有效k；未完成计划k次不能宣称“完整k次稳定性已验证” |
| 评分覆盖 | 有效已评分run数 / 计划run数；另列有效已评分题数 / 计划题数。重试回执不增加分母或分子 |
| 端到端通过率 | 满足任务成功及全部必需门禁的run数 / 计划run数；与条件于已评分集合的模型准确率分别展示 |
| 过程/耗时指标 | 分母仅用该指标真实测得的样本，同时显示测量覆盖；未测量不是0耗时或过程失败 |

该表是验收要求，不声称当前实现已满足。手算控制至少包含“同题1过1错1未评分”和“两题有效重复次数不同”，以检测微/宏平均混用及缺失选择偏差。若产品决定更改指标语义，必须版本化、更新表和测试，不能默默沿用旧名称比较新旧分数。

## 4. 固定 ID 验收矩阵

表中的“+ / − / ≡”分别表示正确正例、应拒绝负例、应保持结论的等价变化。真实测量容差必须预先固定并记录，不能在看到分数后调阈值。测试入口 Txx 在第 5 节。默认状态 REVERIFY，例外见第 2.1 节。

### A. 身份与版本

| ID / 来源 | 可执行控制 | 通过条件与出口 | 测试入口 / 必需层 |
| --- | --- | --- | --- |
| EVAL-01 跨题与提交身份 / H02,H04 | + A 题自己的候选；− 用 B 题模型补录 A；再分别改 case、workflow、candidate/revision、所属文档身份；单变量运行 | 权威准入拒绝错配，scorer 调用次数为 0，不产生 success 回执；正确候选仍可评分。O1/O2/O4/O5 | T01,T02；SERVICE+PRODUCT |
| EVAL-02 数据集真实身份 / H03,H04 | + 已验证题库；− 修改题面/参考/checks 但保留 manifest 声称的 hash；换数据集根目录；CLI/Worker 指向不同内容 | 重新验证实际输入，不能信调用者字段；阻塞理由保留原始证据。O2/O3/O5 | T01,T03；SERVICE+PRODUCT |
| EVAL-03 独立封存与防旁路 / H04,H10 | + 同题已封存三件套；− 缺 seal、同题替换 STEP/FCStd/STL、尺寸或摘要不同、scorer 自报假 hash；直接走内部 observation 入口 | 每件交付独立比对 seal，未知不通过，内部入口不能绕过；错误下载诊断不被无关 dataset mismatch 覆盖。O1/O2/O3/O5 | T01,T02,T03；SERVICE+RUNTIME+PRODUCT |
| EVAL-04 生成构建归属 / H06 | + producer/evaluator 均预期版本；− producer 旧/evaluator 新，再做反向控制；混合 Worker 队列、修改环境但不换真实进程 | 用真实生成/封存历史证明 producer；evaluator 身份另存。不能用评分版本冒充生成版本，缺身份不显示匹配。O2/O4/O6 | T04；SERVICE+PRODUCT |
| EVAL-05 镜像等价身份 / H11 | + tag 与完整 ID 由 inspect 指向同一镜像，依次 score(tag)→score(ID)→重放(tag)；− 将 tag 指向另一个镜像 | 同镜像不制造永久 conflict；不同镜像可区分且不能继承旧有效成绩。保留显示名但以不可变身份比较。O1/O2/O4/O5 | T03,T04；RUNTIME+PRODUCT；OPEN |

### B. 题面、单位和真值

| ID / 来源 | 可执行控制 | 通过条件与出口 | 测试入口 / 必需层 |
| --- | --- | --- | --- |
| EVAL-06 审定绑定单位 / H11 | 20 mm 题，source checks 边长 2、scale=10；+ 20 mm，− 2 mm；保持批准记录不变，只改 scale=1，重跑两件；再测试经独立重新审定的合法配置 | 原配置20通过/2失败；变更后旧批准失效，两件都不得进入正式可信通过；重新批准后按新完整语义判断。不能仅断言 contract hash 变化。O1/O2/O4/O5 | T05,T06；RUNTIME+PRODUCT；OPEN |
| EVAL-07 审定完整性 / H08,H09,H11 | + 题面与参考、检查、单位、模式、坐标策略一致的已审定 fixture；− 未审定、伪批准、遗漏要求映射、参考本身违反题意、批准后改单个语义输入 | 未覆盖/失效审定不可正式通过。审定者身份、输入绑定、理由可追溯；合成 QA 批准不能冒充人工正式审定。O1/O2/O4/O5 | T05,T06；RUNTIME+PRODUCT |
| EVAL-08 独立语义约束 / H08 | + 正确开口；− 居中开口平移10 mm、独立宽×1.2高÷1.2保持面积、底部间隙/偏移/方向单独改变；全部三件套保持彼此一致 | 必需题意违反时 model/final 失败，而非只检测多文件不一致。检查每条题面义务与有效测量的映射。O1/O4/O5 | T05,T06；RUNTIME+PRODUCT |
| EVAL-09 坐标自由度 / H09 | ≡ 题面不限制姿态时整体平移/旋转；− 题面明确中心/轴向/世界坐标时改变相应量；独立检查单位 | 允许的等价变换不误杀，明确约束不被配准消除；固定参考与 invariant 模式各跑。O1/O4/O5 | T05,T06；RUNTIME+PRODUCT |
| EVAL-10 题库准入与范围 / H08,H09,H10 | 列出目标集合每题的审定模式/覆盖义务/输入 hash；对缺失或矛盾题执行正式评分；已审定简单解析几何做正例 | 未审定题不当作正式正确率样本；列出 reviewed/eligible/scored/blocked，不用两题证明100题语义可信。O2/O4/O5 | T05；SERVICE+PRODUCT |

### C. 原生交付与二维几何

| ID / 来源 | 可执行控制 | 通过条件与出口 | 测试入口 / 必需层 |
| --- | --- | --- | --- |
| EVAL-11 多通道结果一致 / H02,H03,H04 | + 正常 verifier；− JSON pass+非零退出、JSON fail+退出0、缺/旧/畸形结果、异常 traceback+FreeCAD退出0、超时 | 必须是本次执行的完整有效成功证据才能成功；scorer/native 任一必需失败传到顶层。O1/O2/O4/O5 | T03,T07；RUNTIME+PRODUCT |
| EVAL-12 完整 bundle / H04,H05 | + STEP/FCStd/STL 全且一致；− FCStd放大20%而另两件不变；缺任一必需格式；显式 STEP-only 与 full-bundle 分开 | 不把 STEP-only 通过描述成完整交付；full-bundle 任一失败非零退出，Live 请求实际要求 FCStd。O1/O2/O4/O5 | T03,T07；RUNTIME+PRODUCT |
| EVAL-13 历史 Body 选择 / H02 | + 两个 Body 布尔并集后保留建模历史的单实体；+ 普通单实体；− 最终实体真的多余/缺失 | 重开后的最终几何与 STEP 比较；不把 consumed Body/hidden construction 重复计数，也不能一律忽略有效对象。O1/O4/O5 | T07；RUNTIME+PRODUCT |
| EVAL-14 装配与多文件选择 / H02,H04 | + 零件及总装文件共存、层级组件；− 缺总装、多个无权威主件、错子件；文件名排序/上传次序改变 | 按可信路由和所有权选主交付，不静默跳过，不任取首文件；合法装配可评分，歧义显式阻塞。O1/O2/O4/O5 | T02,T07；SERVICE+RUNTIME+PRODUCT |
| EVAL-15 STL 实体有效性 / H10 | + 正确闭合实体网格；− 仅开放三角面、破洞、非流形网格，即便可读且包围盒相同 | 本应为实体的交付必须满足预定网格有效性要求；可读性/包围盒不替代实体检查。O1/O4/O5 | T07；RUNTIME+PRODUCT |
| EVAL-16 STL 表面与内部缺陷 / H10 | + 正确表面；− 同包围盒不同形状、10 mm深孔、偏离采样点的多孔/多凹槽；在 seal 前生成并封存所有文件 | 必须由几何检查拒绝，而不是仅靠封存后篡改拦截；双向表面偏差不把实体内部点当表面一致。O1/O4/O5 | T07；RUNTIME+PRODUCT |
| EVAL-17 曲面离散正例 / H09 | + 圆柱及有曲面的合法 STL、多组预定网格精度；− 超容差变形；按固定容差与 STEP/FCStd 对照 | 不因网格与精确曲面布尔退化误杀；不同曲率/尺寸下保留负例检测能力。O1/O4/O5 | T07；RUNTIME+PRODUCT |
| EVAL-18 2D 路由与真实评分 / H02,H04 | + 合法DXF、原有X01/X02路线；− 只含任意直线的可读毫米DXF、缺孔、错误尺寸 | 2D 不被要求无关3D原生文件；非空可读不是题意通过；scorer/归一化/最终门禁一致。O1/O3/O4/O5 | T08,T09；RUNTIME+PRODUCT |
| EVAL-19 DXF 等价画法 / H06 | ≡ 整圆改两半圆、逆方向弧、polyline改line段、分段/顺序改变；− 缺弧、重叠导致有效轮廓不同 | 比较几何覆盖而非实体类型/数量；正确图不能被修复误杀，孔与外轮廓分别验证。O1/O4/O5 | T08；RUNTIME+PRODUCT |
| EVAL-20 DXF 远端短线 / H11 | + X最大30 mm原图；− 在X=1000 mm加0.009 mm孤立线；另测0.011 mm，公差0.01 mm；并跑EVAL-19 | 两个远端额外几何均不应因自身端点抵消而消失；公差只作用于有参考支撑的对应关系。O1/O4/O5 | T08；RUNTIME+PRODUCT；OPEN |

### D. 时序、恢复、状态与持久化

| ID / 来源 | 可执行控制 | 通过条件与出口 | 测试入口 / 必需层 |
| --- | --- | --- | --- |
| EVAL-21 业务终态不可丢失 / H06 | 同一真实几何通过证据，分别搭配成功/失败/取消/未完成任务；再配不同report状态 | 只有满足成功终态的组合能final pass；HTML/JSON/batch退出码一致，原几何分数可审计保留。O2/O3/O4/O5 | T04,T10；SERVICE+PRODUCT |
| EVAL-22 取消顺序 / H11,H13 | 真实排队任务：DB先取消signal后到、signal先到、signal未到、运行中取消；不以Mock活动替代闭环 | DB/Live显示取消时，Temporal与调用方遵循明确取消契约，不能因顺序变成系统FAILED；合法完成并返回cancelled也可，不强制Temporal必须CANCELED。O3/O5/O6 | T10；SERVICE+PRODUCT；OPEN |
| EVAL-23 临时阻塞与等待 / H05,H07,H11 | 先补录产生缺seal诊断，随后封存并自动评分成功；启动批量等待者；再控制长期未恢复、正常评分失败、评分晚于业务完成 | 等待者根据观测生命周期而非一次blocked返回；在期限内得到真正终态；超时明确且不无限等待。同一快照的汇总稳定。O2/O3/O4/O5/O6 | T02,T09；SERVICE+PRODUCT；OPEN |
| EVAL-24 本次回执不冒用旧分 / H07 | + 正确补录；先成功再补错件、返回缺receipt、同请求重放后再写新成绩 | 每次命令报告自己绑定的attempt/receipt；本次失败必须非零，即使canonical保留旧成功；两者都可追溯。O2/O4/O5 | T02；SERVICE+PRODUCT |
| EVAL-25 canonical 仲裁 / H06,H07,H11 | 评分前补录/评分后错件/等价重评/真正矛盾分数四组；颠倒写入顺序 | 诊断不抹掉已封存分数，临时诊断不阻止后续评分；真实冲突明确blocked并有受控恢复记录，不静默覆盖。O2/O3/O4/O5 | T02,T04；SERVICE+PRODUCT |
| EVAL-26 跨进程事务 / H06 | 两个独立进程在同一读后屏障处并发写seal与audit事件；另测receipt与verdict一致提交；串行正例；至少32组并发作为历史复现规模 | 所有字段/事件保留，无半个snapshot、无重复commit；两个exit0不足以通过，必须逐组读回核对。32组不等于数学无竞态证明。O2/O3/O4 | T04,T11；真实多进程文件/服务 |
| EVAL-27 重试、掉线和重启 / H05,H13 | 观察任务排队后暂停专用Worker再恢复；评分中退出；存储暂时不可用后redrive；重放同请求 | 业务封存不等待可选评分；可靠记录失败/恢复和重试边界，不丢任务不双记分。自动恢复与人工redrive分别说明，不能混称。O1/O2/O3/O5/O6 | T02,T09,T11；SERVICE+PRODUCT |
| EVAL-28 投影和诊断持久化 / H03,H04 | attach后finish；下载失败/摘要失败/评分异常；重建终态；回放timeline | 顶层cad_test、quality_matrix、timeline基于同一权威事实；失败不只是日志warning；原始根因不被后续泛化错误覆盖。O2/O3/O4 | T01,T11；SERVICE+PRODUCT |

### E. 指标与展示

| ID / 来源 | 可执行控制 | 通过条件与出口 | 测试入口 / 必需层 |
| --- | --- | --- | --- |
| EVAL-29 历史报告门禁 / H11 | 旧模型pass但缺新版reference证据；分别无source、补source、部分source；合法完整新报告为正例 | 缺字段不能让旧分升级为新可信pass；HTML、model pass@k、final指标都使用各自完整资格条件；历史展示另标。O2/O4/O5 | T06,T12；LOGIC+PRODUCT；OPEN |
| EVAL-30 未评分分母 / H05,H12 | 无poller10条异常行executed=false/attempts=0；再用已评分正确、已评分错误、取消、超时、缺审定组成混合集合 | 十条未评分的scored_runs=0，模型正确率不可用而非10次几何失败；混合集合逐行手算分母，不能fallback布尔passed伪造scored。O3/O4/O5 | T12；LOGIC+SERVICE+PRODUCT；OPEN-REPORT |
| EVAL-31 重复与覆盖口径 / H01,H05 | 单题repeat5：成功/失败/未评分混合；全失败；异常缺attempts；两题重复次数不同 | 不抛KeyError；run率、case至少一次成功、pass@k分开定义；预期次数、执行次数、评分次数、缺失数守恒，不能挑最好一次当pass@1。O4/O5 | T12；LOGIC+PRODUCT |
| EVAL-32 报告可解释性 / H01,H04 | 同批次对比HTML/JSON/JSONL；旧schema渲染；中文错误/多行长原因；一个模型pass但deliveryfail | 不乱码不截断唯一根因；展示身份、模型/交付/最终状态、失败阶段、分母/覆盖、耗时、证据链接。缺耗时用不可用不填0；汇总可下钻。O3/O4 | T12；LOGIC+PRODUCT |

### F. 环境、兼容性与开发纪律

| ID / 来源 | 可执行控制 | 通过条件与出口 | 测试入口 / 必需层 |
| --- | --- | --- | --- |
| EVAL-33 Worker就绪与新旧代码 / H05,H06,H12 | 无poller、错namespace/queue、仅V1或仅activity poller、旧producer、新producer分别运行；记录真实进程构建 | 仅“进程启动”不算就绪；缺依赖显式基础设施失败不计模型失败；重启后核对history身份而不是猜已加载源码。O2/O3/O4/O6 | T04,T09；SERVICE+PRODUCT |
| EVAL-34 跨进程配置 / H04,H05 | CLI/Worker分别设置dataset root与report root；默认路径/自定义路径/不一致三组；完整输出格式请求 | 路径可互达或明确拒绝，hash一致，批量读取的就是该Worker写出的报告；不能以超时掩盖配置漂移。O2/O3/O4/O5 | T01,T09；SERVICE+PRODUCT |
| EVAL-35 非评测模式兼容 / H05,H14 | 普通observe/disabled不配置CADTest；必需CADTest缺镜像；旧内建2D、正常durable提交；source_metadata空/非空 | 可选依赖保持可选，必需路径fail closed；新参数合同上下游同步，原生正常任务不被评测副作用改变。O3/O5/O6 | T09,T11；SERVICE+PRODUCT |
| EVAL-36 包装入口与CI / H04,H14 | 默认镜像与FreeCAD入口，不手工补PYTHONPATH；运行架构/backend/deploy检查；故意让专用部署backend启动失败 | 所有新增文件有ownership；依赖和COPY完整；失败保留容器实际日志再清理，只检查CalledProcessError不算找到原因；CI成功不能靠skip必需项。O1/O5 | T03,T13；RUNTIME+部署验收 |
| EVAL-37 需求结构校验 / H01,用户日志 | 合法acceptance正例；缺嵌套acceptance、零axis、source_quote不在objective、矩形开口残差错误、wood当颜色等畸形输入 | 合法输入不误杀；非法输入走可诊断校验/有界重试或明确失败；不能放宽验收真值换取计划成功。模型输出错误与校验器bug分开取证。O3/O4/O5 | T14；LOGIC+SERVICE |
| EVAL-38 路由与规划性能 / H01,H05 | 多个无关实体任务、2D任务、装配任务；同一固定配置下记录需求解析/路由/规划结果；错误3D→2D控制 | 正确路由由通用规则决定；阶段失败归因一致；性能变化使用同一可信评分合同，不能改变评分口径后比较准确率。O3/O4/O5 | T14,T09；SERVICE+PRODUCT |
| EVAL-39 禁止定向放行 / 用户要求,H08,H09 | 审查case ID/文件名/题号/固定答案特殊分支；同一几何缺陷换尺寸/位置/题号；核查生成输入未泄漏参考答案 | 修共享不变量而非白名单；至少两个无关实例及边界负例；评测真值不可注入生成提示，observe不能篡改任务成功。O1/O2/O3/O4 | 代码审查+相关T组；LOGIC+PRODUCT |
| EVAL-40 验收证据自身可信 / H11,H13 | 从任意PASS行删除一个必需证据或换旧版本证据；检查旧版错误实现是否仍能通过新测试；对取消读真实history末事件 | 缺证据必须失去验收资格；新回归在错误实现上红、修复后绿且正例不退化；测试不得把旧bug写成expected。不能以测试数量替代独立裁决。全部适用出口 | 本文第7、8节；独立复核 |

## 5. 现有测试入口与覆盖缺口

这些链接经过文件存在性核对才可作为入口。它们不意味着每行已有完备自动化，更不意味着本次运行过。测试具体断言和 fixture 必须由执行者检查。

| 入口 | 仓库文件 | 已知限制 |
| --- | --- | --- |
| T01 | [evidence](../../../backend/tests/test_cad_test_evidence.py)、[integration](../../../backend/tests/test_cad_test_integration.py)、[observer](../../../backend/tests/test_cad_test_observer.py) | Mock路径不能代替真实对象下载和服务身份 |
| T02 | [attempt receipts](../../../backend/tests/test_cad_test_attempt_receipts.py) | `test_activity_recovers_missing_seal_through_real_observer_and_integration` 仍不能证明批量消费者等待正确 |
| T03 | [runner](../../../backend/tests/test_cad_test_runner.py)、[self contained](../../../backend/tests/test_cad_test_self_contained.py) | 镜像真实入口/依赖需容器验证 |
| T04 | [validation boundaries](../../../backend/tests/test_cad_test_validation_boundaries.py) | 已有终态、producer、事务、等价重评测试；不能推导取消signal、镜像别名均覆盖 |
| T05 | [semantic admission](../../../backend/tests/test_cad_test_semantic_admission.py)、[semantic CLI](../../../backend/tests/test_cad_test_semantic_cli.py) | `test_semantic_review_binds_prompt_reference_and_check_files` 名字只覆盖三文件，不代表scale也绑定 |
| T06 | [reference contract](../../../backend/tests/test_step_reference_contract.py)、[semantic runtime controls](../../../backend/tests/cad_test_semantic_controls.py) | contract hash变化不代表旧批准失效；原生控制数量不替代逐项义务 |
| T07 | [native selection](../../../backend/tests/test_native_delivery_selection.py)、[native runtime controls](../../../backend/tests/cad_test_native_controls.py) | Python控制脚本需真实FreeCAD；封存后篡改测试不覆盖seal前几何错误 |
| T08 | [DXF geometry](../../../backend/tests/test_dxf_geometry_equivalence.py) | 等价圆弧/线段测试不代表孤立短线覆盖；应补全远端负例 |
| T09 | [external recheck](../../../backend/tests/test_cad_test_external_recheck.py) | `test_strict_wait_ignores_finished_business_report_until_scored` 当前参数含blocked；通过测试不能证明临时blocked正确；真实Temporal测试仍有替身活动 |
| T10 | [terminal contract](../../../backend/tests/test_terminal_status_contract.py)、[live terminal](../../../backend/tests/test_live_evaluation_terminal.py) | `test_cancel_does_not_depend_on_provider_streaming_initialization` 不替代DB取消但signal未到的真实排队场景 |
| T11 | [store](../../../backend/tests/test_live_evaluation_store.py)、[consistency](../../../backend/tests/test_live_evaluation_consistency.py)、[mode](../../../backend/tests/test_live_evaluation_mode.py)、[admission](../../../backend/tests/test_live_evaluation_admission.py) | 多线程不是多进程；当前writer进程退出0不是持久事实完整 |
| T12 | [pass gates](../../../backend/tests/test_cad_test_pass_gates.py)、[HTML](../../../backend/tests/test_cad_test_report_html.py)、[benchmark](../../../backend/tests/test_live_evaluation_benchmark.py) | 必须新增/核对历史缺source、异常行和混合分母断言；只测formatter不够 |
| T13 | [architecture boundaries](../../../backend/tests/test_architecture_boundaries.py)、[CI入口](../../../scripts/ci/run.sh)、[native contracts](../../../scripts/ci/native_contracts.sh) | CI全绿不替代生产服务故障注入；不能把未执行runtime项标绿 |
| T14 | [requirement binding](../../../backend/tests/test_requirement_binding.py)、[coordinate coverage](../../../backend/tests/test_requirement_coordinate_coverage.py)、[planning integration](../../../backend/tests/postgres/test_durable_agent_planning.py) | 仅相关测试入口；颜色、axis、source_quote等逐项自动化覆盖需另查，不宣称已具备 |

### 5.1 实际执行入口

以下是**运行示例，不是本次执行记录**。从仓库根目录开始；先确认本地依赖和隔离环境。命令的成功也只覆盖实际选中的断言。

```powershell
$repo = (Get-Location).Path
$runId = (Get-Date -Format 'yyyyMMddTHHmmss') + '-cadtest-acceptance'
$out = Join-Path $repo "docs/qa/code-review/$runId"
New-Item -ItemType Directory -Path $out -ErrorAction Stop | Out-Null
$env:PYTHONDONTWRITEBYTECODE = '1'
git rev-parse HEAD
git status --short
git diff --check
python .agents/skills/cad-agent-review/scripts/validate_feature_map.py
Push-Location backend
python -X utf8 -m pytest -p no:cacheprovider -q `
  tests/test_cad_test_validation_boundaries.py `
  tests/test_cad_test_attempt_receipts.py `
  tests/test_cad_test_external_recheck.py `
  tests/test_cad_test_semantic_admission.py `
  tests/test_step_reference_contract.py `
  tests/test_dxf_geometry_equivalence.py `
  tests/test_terminal_status_contract.py `
  tests/test_cad_test_pass_gates.py `
  tests/test_cad_test_report_html.py `
  tests/test_live_evaluation_benchmark.py `
  --basetemp "$out/pytest-tmp" --junitxml "$out/pytest.xml" 2>&1 |
  Tee-Object "$out/pytest.log"
$pytestExit = $LASTEXITCODE
$pytestExit | Set-Content -Encoding utf8 "$out/pytest.exitcode.txt"
Pop-Location
```

检查 pytest skip 的原因；真实 Temporal 测试需配置专用 `CAD_TEST_TEMPORAL_TEST_TARGET`。不要把缺环境导致的 skip 算成服务验收。其他 T 组按矩阵补跑，不得只跑此示例就签40项。

离线三件套正式入口（在 `backend` 目录运行，替换占位路径；只给STEP不能证明bundle验收）：

```powershell
python -X utf8 -m benchmark.cad_test_batch score `
  --dataset-root '<隔离QA题库>' --case '<已审定控制case>' `
  --step '<候选STEP>' --fcstd '<候选FCStd>' --stl '<候选STL>' `
  --scorer-image '<不可变镜像ID>' --out '<全新QA输出目录>'
$LASTEXITCODE
```

正式 Live 路径需专用文档和服务，不得复用用户正在建模的文档：

```powershell
python -X utf8 -m benchmark.cad_test_batch live `
  --dataset-root '<隔离已审定题库>' --cases '<正例case>,<负例case>' `
  --repeat 1 --document-id '<隔离文档UUID>' `
  --timeout-seconds 180 --evaluation-timeout-seconds 420 `
  --report-root '<CLI与Worker共用的QA报告目录>'
$LASTEXITCODE
```

这里的“负例case”是事先明确预期的控制任务，不保证大模型必然生成所需错误。确定性几何负例须用离线score/补录受控产物完成；Live生成只验证真实业务链，不能替代确定性反例。

原生批量契约可参考 `scripts/ci/native_contracts.sh`，需要 `SANDBOX_COMMAND`、`SANDBOX_IMAGE`、`CAD_NATIVE_CONTRACT_REPORT` 和其脚本规定的依赖；它覆盖更大原生范围，并非六项最新缺陷的专用一键验收。不要直接执行含旧路径/旧身份的历史QA脚本；先阅读并在新输出目录重建配置。尚无覆盖本矩阵所有项的一键runner，当前按模板逐项执行和复核。

## 6. 最新缺陷的最小抽查套餐

每个套餐都要有错误实现上的反例证据、修复后同反例、合法正例。这里只给设计，不冒充已实施的新测试。

1. **EVAL-06 单位四格**：复制隔离fixture，记录prompt/reference/checks/review/case元数据摘要；scale10分别评分20/2 mm；只改scale为1再评分两次。查旧approval是否失效以及正式分数资格，不只看hash。错误的2 mm不能因旧approval通过。QA合成审定与真实人工审定明确区分。
2. **EVAL-29 三份旧报告**：相同旧score，source缺失/完整/部分三种输入，生成HTML并调用metrics。缺新证据的三份都不能算新版可信成功；完整新证据另作正例。保存HTML正文、汇总JSON而非只存内部布尔值。
3. **EVAL-23 时间轴**：记录t0补录blocked、t1批量开始等、t2seal、t3自动评分完成、t4批量结束；断言t4不能因为t0诊断在t3前当作最终已评分返回。另跑超过截止时间，验证有界超时及后续重汇总规则。
4. **EVAL-22 取消双顺序**：对同样排队任务分别让DB取消先于signal、signal先于DB终态可见；获取history最后事件和调用方结果。不能只查DB=cancelled。再跑无signal但业务已终止的路径，确认不会误报系统失败。
5. **EVAL-20 短线空间支撑**：原DXF、远端0.009、远端0.011三份独立文件；原图应通过，远端两份应失败；同时整圆/两半圆均通过。保留CAD坐标和公差，不能用“短于公差所以删除”修复。
6. **EVAL-05 镜像别名**：先inspect tag及ID确认同一不可变镜像，再通过正式补录入口连跑三次并留每个receipt；canonical不得因名称变化blocked。再把tag实际指向不同镜像的隔离控制，确认真正版本差异仍被识别，不能删除身份字段规避冲突。
7. **EVAL-30 分母手算**：10条无Worker行预期executed=0、scored=0、unavailable=10；另造同题2条可评分结果（一过一错）+1未评分，单题模型准确率1/2、评分覆盖2/3，端到端任务率按单独合同显示。用真实批量异常入口再验证一次，不能只测手工补齐evaluation_scope的理想输入。

## 7. 如何收集足够而不过度的证据

### 7.1 输入与环境清单

每次记录完整commit、tree、tracked diff及未跟踪执行代码摘要；执行镜像不可变ID、运行时和CAD库版本；producer/evaluator build及源码指纹；dataset、case、prompt、reference、checks、单位/坐标/模式、approval与policy身份；Temporal target/namespace/queue；report root和快照版本。不记录令牌/密码。

使用专用DB/租户/对象前缀/文档/Temporal队列和QA输出目录；仅换queue未必隔离数据库中的任务。不得为了控制暂停所有用户Worker、清空共享数据或改原始 `D:\project\projectcad\CAD_test`。上游题库只读；变体在QA副本创建。真实服务/付费模型操作按权限另行批准。

### 7.2 每个控制至少保留

- 唯一ID与variant名，明确变动的一个因素、其他保持不变的条件，以及独立预期来源（题面/解析几何/人工复核）。
- 具体输入文件和摘要、可重放命令、开始/结束时间、超时/资源条件、stdout/stderr和退出码。不要仅截图通过图标。
- 正式结果与O1–O6适用出口；错误为什么应被拒绝、在哪层拒绝、是否实际调用scorer。
- 每个assertion的actual/expected；原始证据路径和hash。允许不同model/delivery状态，但必须符合第3.3节。
- 真实服务控制包含workflow/run/candidate/attempt/receipt ID、history与DB快照；几何控制包含实际测量，不能只引用布尔pass。
- 测试数量及skip/deselect清单、替身列表、未完成层；执行人与独立复核人。

### 7.3 红绿证明与反例族

修复后测试通过前，要证明它能抓住原错误：优先使用已保存的错误版本反例；必要时在隔离worktree/测试环境重跑旧实现，不在用户工作树回退代码。若新测试在旧实现同样绿，必须解释它验证的其他约束，并补能复现原漏洞的控制。

对字段绑定逐个做缺失/错误/过期/语义变更/合法别名；对状态做顺序交换/重复/迟到/中断；对几何做合法表示变化、局部错误与容差边界。不要求枚举无穷输入，但不能只修题号对应的单一数值。修假通过时同时跑合法正例，修假失败时同时跑错误负例。

### 7.4 不能再重复的假闭环

| 旧的错误推断 | 新验收要求 |
| --- | --- |
| 摘要校验通过，所以题目和几何都正确 | 分开EVAL-01/03与06–10/15–20；seal前错误几何也要测 |
| 自动评分最终恢复，所以批量不会提前退出 | EVAL-23跟踪等待者返回时点及其保存的快照 |
| DB取消，所以Temporal取消也正确 | EVAL-22同时读取history末事件和调用方结果 |
| 并发进程exit0，所以没有丢证据 | EVAL-26每组核对两个更新都持久存在 |
| 数百单测通过，所以六项边界也已修复 | 每项必须有反例和出口证据；检查测试是否把bug写成expected |
| 成功两题，所以整个100题评测可信 | 分开流程验收、题库审定范围和模型统计；未审定题不归入可信样本 |
| 这是CADTest上游缺陷，不归接入方负责 | 上游来源不等于安全准入；接入方必须阻止不可信分数成为正式通过 |

## 8. 固定验收范围、触发重验与合并规则

### 8.1 首次可信评测验收

对本次PR首次正式声明“评测可信”，40项必须逐项登记适用性；适用项完成对应控制和必需证据层，明确不适用项由复核人签字。EVAL-37/38涉及生成质量，不以LLM全部答对为通过标准，而以合法输入不回归、异常可诊断、通用逻辑正确为标准。不得用这两项把验收变成无限提升模型分数。

最小真实控制集合覆盖：已审定3D正例及几何负例、原生bundle正反例、保留历史的单实体、装配、2D等价与额外几何、真实异步成功/失败/取消/恢复、跨进程写入、旧报告与异常分母。这不是必须跑100题，也不是只跑两个立方体。

### 8.2 后续变更的重验选择

| 变更面 | 至少重新验证 |
| --- | --- |
| 身份、seal、下载、构建或镜像 | EVAL-01–05、11–12、21、24–30、33–36、39–40及受影响路由 |
| 单位、审定、题库、检查器、参考/坐标策略 | EVAL-02、06–10、15–20、29–32、39–40；再跑完整评分入口正反例 |
| DXF/STL/FCStd选择与几何算法 | EVAL-11–20、24–25、29–32、36、39–40；保留其他路由烟测 |
| 异步、取消、store、回执、报告/metrics | EVAL-21–32、04–05、33–35、40；不可只测被改函数 |
| 生成/规划 | EVAL-04、07–09、18、21、33–35、37–40；确认observe无副作用与题库不泄漏 |
| 纯文档 | 链接/编号/命令/路径/状态来源检查；不制造新的代码PASS |

所有已知OPEN都必须有处置，不能因本轮diff未改该文件而排除。跨版本复用旧证据必须记录输入/依赖/代码等价和复核理由；当前已知反例不得仅复用旧绿证据。合并时检查merge-base及最终构建，rebase/amend后不能只凭旧commit报告。

### 8.3 合并决策

只有以下条件同时满足，才能给出**限定范围的**合并建议：

1. 本轮适用矩阵无FAIL、BLOCKED、NOT_RUN；必需层无skip；已知缺陷全部有反例闭环或经核实不成立的证据，不能以“范围限制”豁免假通过/假失败。
2. 所有必需正例不回归、负例正确拒绝，且结果出口一致；修复不含题号特判、放宽阈值掩盖错误或把未评分计成评分。
3. 当前提交和真实运行身份绑定，CI及有关架构/部署检查通过；运行环境缺失时只能BLOCKED，不用更多Mock抵消。
4. 题库审定范围、模型指标分母和产品支持边界明确；若只验证受控已审定子集，不声称完整原题库准确率已可信。发布范围缩小须在运行准入和产品说明中落实，不能仅写在审查结尾。
5. 独立复核人至少复查所有新缺陷及其相邻变体，能从模板证据重新得出结论；最终合并仍由用户决定。

新发现明确缺陷必须重开相关ID，而不是为按时合并忽略它；没有反例、仅“也许还会有问题”的担忧则单列风险，不无限追加与范围无关的验收门槛。本文不承诺数学意义上零漏洞，承诺的是可核查边界和不夸大证据。

## 9. 持续维护规则

- 新问题先映射现有ID；新机制才新增ID。ID永久稳定、不重用，不因已修复删除负例。历史来源追加，旧报告不重写。
- 修复PR必须更新：影响ID、复现方式、自动化覆盖/缺口、必需服务控制、正反例证据。增加fixture不等于修改真值，审定变更必须独立审核。
- 每份新review必须列出“选了哪些ID、排除了哪些及理由、哪些消费者已检查、还有什么证据缺失”，不得只写“未发现问题”。
- 不把本文复制到`.claude`、`.codex`或其他Agent知识库。共享Skill流程不变，本目录README/USAGE统一指向本文。
- 本矩阵目前是人工可执行的验收规范，**未实现自动阻断CI或自动覆盖统计**。未来若引入自动gate，需另行审查并验证gate本身不会接受缺证据结果。
- 文档有效性也需抽查：第6节任一反例若不能从执行记录定位并重放，对应行应重开。后续维护者必须更新过期测试路径和命令，不能让矩阵退化为愿望清单。
