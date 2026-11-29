# CADTest 验收执行记录：<日期>-<提交>-<review-id>

> 从[固定验收矩阵](../cadtest-acceptance-matrix.md)选项填写。本模板不代表执行过。复制到code-review根目录时，将链接改为 `cadtest-acceptance-matrix.md`。

## 1. 验收声明

- 矩阵版本：
- reviewer / 独立复核人：
- Git base / HEAD完整SHA / tree / dirty patch摘要 / 未跟踪执行代码摘要：
- 环境、输入、业务代码是否改动：
- 目标声明（流程可靠性 / 已审定集合准确率 / 模型性能）：
- 支持的路由、集合、审定范围和明确不支持的边界：
- 初始结论：NOT_RUN。最终只能基于逐行证据填写。

## 2. 环境与真值清单

| 项目 | 实际值 / 证据路径 / SHA-256 |
| --- | --- |
| producer源码/构建/真实进程与封存历史 | 待填 |
| evaluator源码/构建 | 待填 |
| runtime不可变镜像ID / 别名 / CAD库版本 | 待填 |
| dataset/case/prompt/reference/checks身份 | 待填 |
| 单位、坐标/配准、评分模式、policy版本 | 待填 |
| approval输入绑定、审核人、范围、QA合成标记 | 待填 |
| Temporal target/namespace/queue及poller | 待填 |
| 隔离DB/租户/文档/对象前缀/report root | 待填，不填凭据 |
| 本次真实服务/付费调用授权范围 | 待填 |

## 3. 范围与逐项结果

为所有适用ID各填一行；排除ID也逐项写理由，不接受“其他都不相关”。PASS必须关联控制明细和原始证据。

| ID | 适用性与理由 | 修复责任人 | 控制variant清单 | 需要证据层 | 实际证据层/替身 | 结果 | 证据索引 | 缺口/独立复核 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| EVAL-xx | 待填 | 待填 | 正例/负例/等价/时序 | 待填 | 待填 | NOT_RUN | 待填 | 待填 |

## 4. 每个控制的原始记录（重复此节）

- ID / variant / 关联历史问题：
- 输入位置与摘要：
- 单一变化因素、固定条件、独立预期及依据：
- 完整命令、CWD、非敏感配置、开始/结束时间、timeout：
- stdout/stderr/退出码文件：
- 修复前红证据 / 修复后绿证据 / 合法正例：
- 实际scorer调用次数和生成/评分是否使用替身：
- workflow/run/candidate/revision/attempt/receipt身份：

| 出口 | expected | actual | 原始证据路径+摘要 | 断言结果 |
| --- | --- | --- | --- | --- |
| O1 scorer/native与退出码 | 待填 | 待填 | 待填 | NOT_RUN |
| O2 seal/回执/canonical | 待填 | 待填 | 待填 | NOT_RUN |
| O3 DB/Live/timeline/quality_matrix | 待填 | 待填 | 待填 | NOT_RUN |
| O4 JSON/JSONL/HTML/metrics | 待填 | 待填 | 待填 | NOT_RUN |
| O5 各CLI输出/退出码 | 待填 | 待填 | 待填 | NOT_RUN |
| O6 Temporal历史/调用方结果 | 待填 | 待填 | 待填 | NOT_RUN |

不适用出口填写理由，不直接删行。几何补充数值/单位/公差；时序补充t0…tn和屏障；并发补充每轮读回字段；指标补充分子/分母手算过程。

## 5. 测试覆盖与未执行层

- pytest / CI命令、日志、exit code、通过/失败/skip/deselected：
- 实际新增或核实的断言（不能只列文件名）：
- 未运行测试和原因，恢复执行的条件：
- 历史证据复用项、版本等价依据、独立复核签署：
- 正常功能回归控制（2D/3D/装配/历史Body/非评测模式）：
- 未审定题数、eligible数、scored数、unavailable数；与准确率的关系：

## 6. 最终决定

- 适用ID数量 / PASS / FAIL / BLOCKED / NOT_RUN / N/A（校验总数）：
- 已知OPEN逐项处置：
- 当前阻止合并的具体ID：
- 新发现的问题及矩阵ID：
- 抽查的控制与复核结果：
- 结论：FAIL / BLOCKED / 有范围限定的PASS；不得仅写“全部闭环”。
- 能够证明什么：
- 不能证明什么：
- reviewer签署 / 独立复核签署 / 时间：

验收记录和证据按日期追加，不覆盖以前失败记录。最终建议不能取代用户合并授权。
