# WordsWave CAD 项目清理审阅清单

## 2026-12-23 执行记录

已按本次确认的 44 项完成工作区清理。未提交、未发布。下方 A–H 明细和原核验表记录清理前的依据及行号，保留供复核。表中未列为已执行的编号继续保留。

| 批次 | 已执行编号 | 内容与边界 |
|---|---|---|
| A | A01、A02、A05 | 补齐空检索器的筛选参数，本地独立采样关闭代码缓存。前端不再重发面板源码。保留普通任务缓存、服务端旧消息兼容、任务与修订恢复 |
| B | B01–B08、B10–B12 | 移除旧静态分析分支、无调用入口和重复导入。保留 B09、线性分析、旧任务按 ID 恢复和 V1 Activity 接口 |
| C | C01–C03、C05–C07 | 删除旧抽屉、闲置状态和类型，去重翻译并保留旧英文确认文案的反向映射。移除无渲染的样式，合并侧栏声明 |
| D | D01、D02、D04、D05 | 前端包名调整为 `wordswave-cad-frontend`，显式声明 `three-stdlib` 类型依赖，移除 `react-markdown` 后锁文件净减少 79 个包。后端移除 `aiofiles`、`pyrender`，CI 单独保留 `networkx==3.6.1` |
| E | E01–E04、E07、E08、E10、E14、E15、E17 | 复用快照和 DFM 转换、结果与工件字段、评测读取、步骤回调、模型客户端懒加载、规划数据转换及弹层布局。测试按模块显式启用共享准备和清理，Compose 复用公共配置 |
| F | F01–F07、F09 | 修复失效引用、统一发布与工程历史索引、校正 CI 和架构记录。增加文件归属反查，移除 4 条已解除的历史豁免，保留 511 条。补齐打包排除项，收窄旧插件忽略规则 |
| G | G01、G03 | 移除 40 个 Python 字节码目录、5 个工具缓存目录、18 个 Finder 元数据文件，逻辑大小共约 73.6 MiB。两个空技能目录均用 `rmdir` 移除。保留业务数据、验收工件、私有备份及现有前端发布产物 |

### 执行后核验

| 范围 | 结果 | 证据和限制 |
|---|---|---|
| 本地评测与回归 | 通过 | 修正前同一输入三次只规划一次，禁用检索会因 `part_type` 报错。修正后检索开关与串行、并发的四种组合均运行三次规划和生成，缓存命中和未命中计数均为零。使用真实编排器，模型和执行器使用测试替身 |
| 后端离线测试 | 3,154 通过，456 跳过 | 在临时源码副本运行 `pytest -m 'not docker and not llm'`。移除全部七个间接或直接包的反例中有 5 个网格测试失败，定位到 Trimesh 分割开放网格需要 NetworkX。恢复 CI 的原锁定版本后，屏蔽其余六个包复测通过。生产沙箱的独立锁文件未改 |
| 文件与接口 | 通过 | 临时文件的多段上传和下载、STL 四视图与 DXF 读取均通过。对照修改前后的模型，序列化字段、参数提取和必填集合一致。`GenerateResponse` 的 JSON Schema 必填字段排列顺序有变，`request_id` 仍必填 |
| 数据库 | 62 通过 | 临时 PostgreSQL 18 升级到 0034，分组换序后复跑通过。另单跑 5 项事件测试，并直接验证两种种子数据、正常清理及受控异常后再运行。临时库已关闭。未运行 MinIO、Temporal 与 Podman 联合场景 |
| 前端 | 213 通过 | 干净安装、lint、TypeScript 与生产构建通过。使用本地 Chromium 和模拟接口，桌面与手机的 7 张对照截图一致，1,498 对中英文文本和标题均可往返。跨项目切换和断线重连只发送预期任务恢复及在途请求查询，未发送面板源码 |
| 架构、部署与 CI | 通过 | 22 个功能域、410 个引用路径。CI 策略、架构边界、后端核心 Ruff 规则、68 个 CI 测试与 40 项子测试通过。8 个 Compose 服务的 YAML 展开结果与原配置一致。未构建部署镜像 |
| 资料 | 链接检查通过，旧证据缺失 | 扫描 132 份 Markdown，已跟踪文件连同本次新增文件可独立解析本地文件链接。61 处旧附件引用保留名称及原路径，标注缺件。7 个本机归档目标未纳入公共文档依赖。工程历史索引位于 `docs/archive/engineering-history.md` |
| 严格类型检查 | 既有失败 | mypy 1.17.1 在 `backend/app/execution/contracts.py:93` 报告 `**limits` 缺少类型注解。未修改的 `6e7e97f` 基线同样失败，该文件未改 |
| 实际产品验收 | 跳过 | 未执行付费模型建模、真实 FreeCAD、完整服务联调或生产验证。离线结果不提供新的真实模型误拒率、漏验率或修复成功率 |

## 原始审查范围

**审查基准**　2026-12-22 23:29（上海时间）整理。审查者为 Codex 主审及 1 名独立上下文审查者，审阅编号为 `codex-cleanup`。审查针对整个工作树，期间 HEAD 从 `b55e615` 更新到 `6e7e97fb0670f5f57bbc5ba6006b5b120cbb8644`，下列结论按后者复核。

新增本文前，主项目共 2,161 个非忽略文件，其中 1,763 个已跟踪，398 个未跟踪且均在 `docs/qa/`。已跟踪文件相对 HEAD 无差异。本机忽略目录另外抽查，未读取密钥或私有备份正文。以下路径相对仓库根目录，花括号表示逐个列举，星号只表示同类文件范围。

## A　先修复会改变用户体验或评测结论的问题

| 编号 | 文件与位置 | 问题与依据 | 建议处理 | 影响与验收 |
|---|---|---|---|---|
| A01 | `backend/benchmark/eval.py:51–55,253–258`、`backend/app/agent/orchestrator.py:250–256` | `--no-rag` 使用的空检索器只接收查询和数量。实际生成还传入 `part_type`、`features`、`modeling_hint`，用真实签名绑定已复现 `TypeError` | 统一检索器接口，关闭检索时返回空列表 | 防止评测把接口异常记成模型失败。用相同任务覆盖检索开启和关闭 |
| A02 | `backend/benchmark/eval.py:253–264`、`backend/app/agent/orchestrator.py:193–210,497–499` | 多次采样共用一个编排器。成功的非装配生成会缓存代码，后续命中可跳过规划和生成 | 独立采样时禁用代码缓存，保留缓存功能专项测试 | 串行重复同一用例，逐次核对规划与生成调用。并发运行也要记录是否命中缓存 |
| A03 | `backend/benchmark/eval.py:272–292,394–415,515–534`、`backend/benchmark/live.py:199–215` | 实时分支未应用 `--no-rag`，报告却按命令行标记检索状态。实时等待期限也可能与报告值不同 | 拒绝不支持的组合，记录执行模式、实际检索状态、实际等待期限和响应模型标识。未知字段明确标为未知 | 防止把不同实验当作同条件运行。核对实时提交参数、报告、历史报告读取 |
| A04 | `backend/app/llm.py:218–241,335–344`、`backend/benchmark/eval.py:525`、`backend/benchmark/compare.py:32–51`、`backend/benchmark/cad_eval.py:23` | 当前适配器丢弃温度，评测仍填 `0.2`。合成报告仅改变温度会被拒绝，本地与实时模式混比却会通过 | 清理调用端无效温度参数，保留旧参数过滤。比较器校验执行模式和实际生效配置，旧报告缺信息时明确提示 | 避免门禁误拒或放过不可比结果。更新 `backend/tests/test_llm_config.py` 和 `backend/tests/test_eval_cases.py` 中相应对照 |
| A05 | `frontend/src/hooks/useWebSocket.ts:69–87,146,675–695`、`frontend/src/components/project/ProjectSidebar.tsx:78–81`、`frontend/src/components/workspace/EngineeringWorkspace.tsx:83,576,709` | 重连按面板发送代码和装配数据，切换项目还会重发。`backend/app/api/websocket.py:759–762` 收到 `restore_context` 消息后直接跳过 | 移除前端发送函数、调用及属性传递。保留后端忽略旧消息的分支、修订恢复上下文、`restore_task`、快照及事件游标 | 减少无效流量。验证断线重连、跨项目切换、在途请求恢复、旧客户端无法注入状态 |
| A06 | `backend/app/workers/workflow_worker.py:43,64,117–119`、`backend/app/workflows/activities.py:81–88,452–502`、`backend/app/workflows/modeling.py:38–58` | V1、V2 各构造一套完整 Activities。默认各自读取 63 份示例并拟合索引，向量模式还可能重复写入索引 | 仅为使用该组件的队列构造检索器，或延迟初始化。保留独立队列、Activity 名称和依赖注入 | 减少启动开销。核对两种检索模式的构造次数、首次请求和历史回放，尚未测量性能收益 |

A04 涉及的调用端位于 `backend/app/agent/{code_gen,planner,multi_step,assembly_planner}.py`、`backend/app/freecad/operation_generator.py` 和 `backend/app/validation/{durable_visual,vision_validator}.py`。仅处理确认被当前适配器忽略的温度参数，保留预算、暂停恢复和请求身份校验。

## B　后端可删除候选

路径以 `backend/app/` 为基准。除明确标注整文件的项目外，只处理列出的符号和专用导入。删除前复查动态加载、测试替换以及架构清单中的关联项。

| 编号 | 文件与位置 | 清理内容及原因 | 保留范围与潜在影响 |
|---|---|---|---|
| B01 | `sandbox/code_analyzer.py:639–1274,16–26` | 删除 636 行旧方法 `_check_body_derived_double_subtraction`、其专用的 `_CadQueryFunctionSummary` 和无读取者的 `applies_subtraction` 属性。第 68、88 行均调用线性实现 | 保留 `_CadQueryValueProvenance`、`_check_straight_line_double_subtraction` 和公开入口。回归双重减料、合法独立切削及循环分支，防止误拒 |
| B02 | `sandbox/code_analyzer.py:410–413`、`agent/code_gen.py:594–626` | 移除仅赋值的 `in_profile` 和无人调用的 `_close_truncated_code`。修复响应已由第 243–252 行检测截断 | 保留旋转轮廓检查和截断失败处理，不自动补写模型代码 |
| B03 | `dfm/rule_engine.py:24–87` | 删除 `_enrich_from_knowledge_graph`、两份专用映射和空构造函数。当前第 108–114 行使用冻结配置或保存规则，旧函数会覆盖已有阈值 | 保留规则执行、测量证据及 `api/knowledge.py` 推荐接口。验证知识库更新不影响冻结要求 |
| B04 | `agent/design_brief.py:11–35`、`dfm/dfm_scoring.py:12` | 删除仅有定义的 `_ARTIFACT_TYPE_LABELS`、`_POSTURE_LABELS`、`_PROCESSES` | 保留当前设计摘要、提问、评分和工艺推荐函数。回归空输入和多工艺场景 |
| B05 | `services/candidate_continuation.py:13–36` | 删除无调用的 `continuation_artifact`。`services/workflow_admission.py:59–70` 和 `workflows/revision_inputs.py:33–67` 已校验候选状态、基准、版本及工件身份 | 保留同文件 `takeover_baseline` 及现行校验。验证旧候选、错误摘要和过期基准仍被拒绝 |
| B06 | `agent/run_store.py:414–465` | 删除无调用的 `get_latest_resumable_run_for_panel`、`get_latest_resumable_run`、`get_latest_run_for_panel` | 保留 `get_run` 和 `list_steps`，旧任务仍由 `api/websocket.py:72–96` 按 ID 恢复 |
| B07 | `main.py:166`、`workflows/local.py:238–245` | 删除无读取者的固定零值 `reconciled_local_workflow_runs` 及无调用的全局工厂 `get_local_workflow_manager`、专用单例 | 保留 `LocalWorkflowManager` 类、兼容存储和生命周期测试 |
| B08 | `topology/step_resolver.py:32–51`、`sandbox/output_files.py:29–30` | 删除无调用的 `bind_step_feature` 和模块级 `find_stl_in_output` | 保留 `resolve_step_topology`、`find_file_in_output` 及测试会替换的编排器同名私有方法 |
| B09 | `domain/audit.py`、`domain/usage.py`、`repositories/identity.py:145–156` | 前两份整文件只定义未被使用的 `AuditRecord`、`UsageEntry`。另有 `reconcile_quarantine`、`count_principals` 两个未发现调用的函数 | **待确认外部脚本**。仅在无外部导入后删除。保留真实审计、计量仓储、隔离身份生成、数据库表和迁移 |
| B10 | `api/documents.py:12,20–21,29,34,36,40–43` | 清理 11 个闲置导入。第 363 行已委托 `services/document_operations.py` 处理租约、变基及提交 | 同一行可能有仍在用的符号。保留请求模型、错误转换和权限检查，重新核对架构豁免 |
| B11 | `workflows/activities.py:24,46`、`workflows/handlers/decomposition.py:5,9`、`workflows/handlers/{cad_execution,candidates,native_generation,planning,source_generation}.py` | 各去掉一份重复的 `planning_error` 和 `DurableAgentPlanner` 导入。清理五个 Handler 无用或被局部变量遮盖的 `legacy_modeling.plan` 导入 | 保留 `legacy_modeling.plan` 的 V1 注册、旧导出和测试接口。禁止按静态告警批量删除 |
| B12 | `backend/benchmark/runner.py:10,23,26`（仓库根目录） | 删除未用的 `sys` 导入、`geo_validator` 实例及其专用导入。实际判断读取生成响应中的验证结果 | 保留旧 20 例题库和手动基线入口，验证结果格式不变 |

## C　前端清理

路径以 `frontend/src/` 为基准。从 `main.tsx` 出发可达 151 个 TS/TSX 文件中的 149 个。未进入导入图的两个文件分别按 C01 和 H03 处理。

| 编号 | 文件与位置 | 清理内容及原因 | 保留范围与潜在影响 |
|---|---|---|---|
| C01 | `components/agent/AgentDrawer.tsx` | 建议整文件删除。工作区第 696 行直接挂载 `AgentPanel`，`frontend/tests/agent-context-isolation.regression-1.test.ts:11–12` 明确检查不再使用旧抽屉 | 同步清理 `docs/architecture/modules.json` 中该文件归属。保留通用 `WorkspaceDrawer`，回归桌面和手机布局 |
| C02 | `stores/sessionStore.ts:202,219,643–681,1104–1114` | 删除 `restorePanelResult`、`hydratePanel` 的类型和实现。项目恢复使用 `loadSession` 和 `applyDurableSnapshot`，历史回退通过 `restoreRevision` 提交 | 保留会话存储合并逻辑。验证刷新、恢复旧会话、切换项目及历史修订审阅 |
| C03 | `auth.ts:102`、`utils/manufacturingProfiles.ts:69`、`types/engineering.ts:3,263` | 清理仅有定义的 `authHeaders`、`getManufacturingProfilePreset`、`AsyncStatus`、`RawParameterMap` 及相应闲置类型导入 | 保留 `authFetch`、工作区身份处理、401 处理和预设列表。检查类型、登录和预设选择 |
| C04 | `services/clients/documents.ts:31`、`services/clients/tasks.ts:22,41–52` | `getDocumentCollaboration` 和 `listDurableTaskEvents` 暂无内部调用，仍由兼容门面转出 | 暂缓删除。确认外部调用及恢复场景后再收缩导出，不删除服务端协作和事件接口 |
| C05 | `i18n/I18nProvider.tsx:17–1524` | 1,503 条翻译中有 4 组完全重复，中文“已发送确认，等待任务更新”在第 234、1430 行对应不同英文。另有 18 组英文对应不同中文 | 先去重相同词对，再确定冲突译法。反向翻译需保留必要别名，验证中英往返后状态含义不变 |
| C06 | `index.css:554–659,690–736,771–854,1848` | 候选为旧 `ww-agent-artifact-card`、`ww-agent-run`、`ww-agent-composer`、`ww-agent-send` 选择器及 `--chat-hover`。当前输入框使用 `ww-chat-composer`、`ww-chat-send` | 只删除确认无渲染的选择器。保留共享选择器、翻译跳过标记和 `TaskCard.tsx:77` 动态拼接的类。先做移动端及错误状态截图对照 |
| C07 | `index.css:1413–1518,2050–2057` | 侧边栏、品牌和会话行等选择器多次声明。合并重复属性 | 保留断点、层叠顺序与激活态差异。检查折叠、悬停和移动端 |

## D　依赖调整

| 编号 | 文件与依赖 | 判断依据及建议 | 风险与验证 |
|---|---|---|---|
| D01 | `frontend/package.json:17`、`frontend/package-lock.json` 的 `react-markdown` | 源码、QA 和测试均无导入。移除根依赖后，现有锁文件图预计减少 79 个可达节点，含该包本身 | 用包管理器重新生成锁文件，干净安装后验证消息展示、构建和测试。79 是静态推算，实际安装变化待测 |
| D02 | `backend/requirements.txt:10,14` 的 `aiofiles`、`pyrender` | 未发现业务、评测或脚本直接加载。当前本地渲染使用 Matplotlib 和 Trimesh，沙箱渲染使用 PIL。建议移除直接声明 | 通过 `scripts/ci/lock_dependencies.sh` 重解 `backend/requirements.lock` 和 `backend/requirements-ci.lock`。保留仍被间接依赖的包，验证文件上传下载、DXF 和四视图 |
| D03 | `backend/requirements.txt:13` 的 `chromadb` | 默认 TF-IDF 不加载它，`backend/app/workflows/modeling.py:38–43` 在向量模式直接导入它 | 保留现状或单独提供向量检索安装选项。两种模式均有可用镜像前，不能从通用环境移除 |
| D04 | `frontend/package.json`、`frontend/src/components/viewer/{CameraFit,CameraLink,ViewControls}.tsx` | 三处直接从 `three-stdlib` 导入类型，现由 Drei 间接安装。建议显式声明开发依赖或改用已有直接依赖提供的等价类型 | 避免升级后缺少类型，验证相机联动和控制器类型 |
| D05 | `frontend/package.json:2`、`frontend/package-lock.json` | 包名仍为 `cad-frontend-tmp`。作为独立可选项调整为正式名称 | 先确认无脚本或构建产物依赖旧名称。只改元数据，不联动升级依赖 |

## E　建议合并的重复实现

按风险拆分实施。共享数据转换可以先做，事务、权限、工作流、构建清单分别验证。下表只合并重复部分。

| 编号 | 文件与位置 | 拟合并的内容与证据 | 必须保留的差异及验证 |
|---|---|---|---|
| E01 | `backend/app/storage/history.py:165–169,199–222`、`backend/app/storage/postgres_history.py:930–934,1458–1481` | `_snapshot_status` 和 `_restored_snapshot_result` 函数体相同，提取纯转换函数 | 保留两种数据库读写方式及测试引用。`backend/tests/test_model_snapshots.py:189–225` 已有双实现对照 |
| E02 | `backend/app/dfm/rule_store.py:274–287`、`backend/app/dfm/postgres_store.py:18–31` | 两个数据库的行转 `DFMRule` 实现相同，抽取公共映射 | 保留租户隔离、查询和版本控制。逐字段比较工艺、阈值和启用状态 |
| E03 | `backend/app/models/schemas.py:287–321,662–698`、`frontend/src/types/engineering.ts:179–189`、`frontend/src/types/index.ts:546–555` | 后端两类结果共享多数属性和参数提取校验器。前端两种工件结构共享 8 个字段。分别在各自语言内复用基础定义 | 保留 `request_id` 必填差异、`parameter_state_sha256`、旧 `dfm_analysis` 及工件时间字段。核对 API 和旧快照序列化 |
| E04 | `backend/app/evaluation/{complexity_profile,repair_gain}.py:9–24` | `_timeline` 和 `_evidence_by_id` 实现一致，可共享报告读取函数 | 用缺失证据、空时间线及正常数据对照。保留各自计算公式 |
| E05 | `backend/app/evaluation/{mode,contracts}.py`、`backend/benchmark/cad_tests/{mode,contracts}.py` | 模式枚举、环境解析和 `_json_value` 转换重复。复用纯函数或建立一致性测试 | 离线评测不应启动应用或连接服务。保留旧枚举导入路径和报告格式 |
| E06 | `backend/app/evaluation/integration.py:61–104`、`backend/app/workflows/activities.py:91–125` | 成功、失败与耗时记录有 28 行相同逻辑。抽取公共记录部分 | 保留 Activity 与模型任务各自的事件 ID、调用方式、取消及 `ProviderPaused` 处理。评测记录失败不能改变任务结果 |
| E07 | `backend/app/agent/{multi_step,orchestrator}.py`、`backend/app/agent/{assembly_planner,code_gen,planner}.py`、`backend/app/validation/vision_validator.py` | 两处 `_call_step` 和四处延迟创建客户端的属性实现相同。分别提取回调辅助方法与客户端工厂 | 保留实例级生命周期、测试注入、任务预算及用量上下文，不跨请求共享可变状态 |
| E08 | `backend/app/geometry_ir/planner.py:26–34`、`backend/app/validation/verification/evaluator.py:37–45` | `_mapping_view` 完全相同，可复用纯数据转换 | 保持设计规划与独立验收判断分离，不能让生成方案替代验收依据 |
| E09 | `frontend/src/hooks/useWebSocket.ts:134–139,255–269`、`frontend/src/hooks/useCloudDocument.ts:95–101` | 三处构造连接地址和令牌，协议来源与地址处理方式存在差异。统一 URL 和认证构造 | 分别保留会话、任务、文档的路径、工作区、事件游标和重连策略。验证 HTTPS、代理及跨域组合 |
| E10 | `frontend/src/components/common/WorkspaceOverlay.tsx:16–68` | 抽屉和对话框重复处理嵌入布局、标题、关闭按钮、页脚和焦点 | 保留抽屉侧滑与对话框居中差异，验证键盘关闭、焦点返回、嵌入及小屏布局 |
| E11 | `backend/app/workflows/handlers/cad_execution.py:192–251,731–789` | 两个内核重复构造对象路径、上传、校验摘要和大小、清理心跳。抽取单个工件的上传与校验 | 保留 FreeCAD 的 `verification_step` 分流、原生来源和 STEP 导入校验。独立验证文件不能混入用户交付 |
| E12 | `backend/app/workflows/handlers/cad_execution.py:260–299,847–886` | 两段 40 行提交逻辑去掉缩进后相同。可将完成尝试、接纳清单、推进状态及生成回执集中处理 | **高风险**。保持同一租户事务、租约代次、替换关系和幂等语义。模拟过期租约、重复提交、事务中断及取消 |
| E13 | `backend/app/services/durable_submission.py:602–664,681–740` | 首次受理和幂等重放重复构造启动参数、记录及返回结果，其中 39 行一致 | **高风险**。保留首次基准授权及选区冻结、重放对旧载荷的处理和 `require_worker_ready=False`。验证启动中断重入、冲突键与过期版本 |
| E14 | `backend/tests/postgres/`、`backend/tests/integration/` | PostgreSQL 测试中 8 个迁移 Fixture 和 10 个连接生命周期 Fixture 分别相同。集成测试另有 6 个相同生命周期 Fixture | 在各测试目录分别共享。保留事件循环、模块作用域、数据库清理顺序及隔离，不能减少测试用例或断言 |
| E15 | `backend/tests/postgres/{test_artifact_commit,test_change_sets}.py`、`backend/tests/integration/{test_change_set_api,test_websocket_replay}.py` | 两组分别有 43 行、39 行重复准备逻辑。复用种子数据和清理函数 | 验证单独运行、交叉运行和失败后再次运行均能隔离数据 |
| E16 | `backend/sandbox/Dockerfile`、`deploy/tencent/Dockerfile.sandbox`、`deploy/tencent/verify-images.py` | 三处均维护 51 个相同的源文件与容器目标路径。用一份映射生成或核对重复声明 | 保留完整构建、增量构建及独立镜像字节核验。继续运行 `scripts/ci/tests/test_tencent_runtime_sources.py`，验证漏拷和错名能被发现 |
| E17 | `docker-compose.yml:99–165` | API 与 Worker 有 15 个相同环境变量，构建定义及环境文件也一样。用 YAML 锚点复用 | 对比展开后的服务配置。仅 Worker 可挂载 Docker Socket，保留 API 的可信代理配置、网络及健康检查 |
| E18 | `.github/workflows/ci-quick.yml`、`.github/workflows/ci.yml` | 后端、前端、架构任务分别共享 5、6、4 个相同步骤。可复用环境准备和执行步骤 | 保留触发条件、必需 Job 名称、证据上传、完整回归门禁及合并验证。不能把付费模型用例加入普通 PR |

## F　文档、配置及评测档案

| 编号 | 文件与位置 | 问题与原因 | 建议处理及影响 |
|---|---|---|---|
| F01 | `docs/README.md:14`、`docs/qa/code-review/2026-12-*.md` | 两处引用已不存在的 `CLAUDE.md`，另有 5 处指向旧审阅技能路径 | 现行说明指向 `AGENTS.md`。历史记录补充现行位置 `docs/qa/code-review/references/` 或 `scripts/architecture/`，保留审查当时的事实 |
| F02 | `docs/qa/acceptance-remediation-2026-09-10.md`、`docs/qa/tencent-deployment-2026-09-11.md` | 分别有 52 处和 9 处链接指向当前缺失的 `.gstack/qa-reports/` | 找到原件时核对摘要并恢复引用，否则明确标记证据缺失。不得根据历史文字补造实测数据 |
| F03 | `docs/README.md:22`、`docs/qa/code-review/references/review-memory/` | 8 处已跟踪链接指向 7 个本机未跟踪目标，含退役插件报告和 `REPLAY.md` | 清理前先决定哪些报告经脱敏后纳入版本管理，哪些仅保留档案索引。用干净检出视角核验链接 |
| F04 | `README.md:20`、`docs/README.md:61`、`deploy/tencent/README.md:18–21` | 对“最新”发布状态分别引用 9 月不同记录，本地也没有文中所称的 `deploy/tencent/release.json` | 统一发布索引，标注报告日期和清单生成位置。未核对运行环境前不推断线上版本 |
| F05 | `docs/architecture/module-boundaries.md:36,45,55`、`docs/architecture/modules.json:974` | 文档写 24 域、空基线和迁移 0033。实查映射为 22 域，显式历史豁免 515 条，迁移目录已有 0034。归属表还含已移除的 `backend/app/validation/feature_requirements.py` | 更新文档口径，删这一条失效归属，补充反向存在性检查。保留实际豁免与迁移，仓库迁移编号不能代替线上核验 |
| F06 | `docs/ci.md:7` | Quick CI 已排除 `main`、`master` 的分支推送，文档仍写所有分支 | 与实际触发条件同步，注明完整 CI 接管受保护分支 |
| F07 | `docs/native-reliability-*.md`、`docs/native-eval-*.md`、`docs/freecad-*.md`、`docs/superpowers/{plans,specs}/` | 阶段进度、旧模型评测和正式报告并列，容易把历史限制当成当前配置。未发现逐字节完全相同的 Markdown 副本 | 为旧计划和阶段稿增加历史索引，保留原始失败、复测及仍有效规范。模型现行规则以 `AGENTS.md` 为准 |
| F08 | `backend/benchmark/eval.py:48,555–562`、`backend/app/evaluation/integration.py:25–26`、`backend/benchmark/README.md:21–40` | 同一结果写入运行目录和顶层两份 JSON，报告根目录还在两处定义。文档示例与实际运行目录不一致 | 统一可配置的根目录，本机评测按 `local/evaluation/` 管理。保留一份正式结果及旧路径读取兼容。API、Worker 与 `backend/benchmark/live.py:231–235` 必须能读到同一报告 |
| F09 | `.dockerignore`、`.gitignore` | Docker 忽略清单未显式排除根 `data/`、嵌套类型检查缓存等。Git 仍有退役插件时期的 .NET 忽略规则 | 补齐本机数据库和缓存排除。仅在确认无旧工具依赖后收窄 .NET 规则，避免误纳入二进制和私有数据 |

## G　本机文件和历史证据

**可再生成的缓存、待归档工件和不可直接删除的数据分开处理。** 容量为审查时近似值。重复逻辑大小按文件内容计算，实际可回收空间还受硬链接及文件系统共享数据影响。

| 编号 | 对象 | 判断依据 | 建议处理及影响 |
|---|---|---|---|
| G01 | `.pytest_cache/`、`.ruff_cache/`、`backend/{.pytest_cache,.ruff_cache,.mypy_cache}/`、主项目内的 `__pycache__/`、`*.pyc`、`.DS_Store` | 工具或系统可重新生成，单是 mypy 缓存约 64 MiB | 可在相关进程停止后清理。下次检查需重建缓存。范围排除 `local/`、私有备份和验收原件 |
| G02 | `frontend/node_modules/`、`frontend/dist/` | 约 324 MiB 和 1.9 MiB，均可重建。后端静态服务和生产前端打包会读取 `dist/` | 按需清理，先确认可重装依赖，且没有服务或待发布版本依赖当前产物。重建后占用会恢复 |
| G03 | `.agents/skills/`、`.claude/skills/` | 原项目技能迁移后留下的本机空目录 | 仅在仍为空且无本机工具依赖时移除，收益很小 |
| G04 | `backend/benchmark/reports/` | 约 87 MiB，含历史基线、实时记录及旧验收结果 | 先确认基线参数和报告读取方，配合 F08 归档。不可按生成日期直接清空 |
| G05 | `docs/qa/code-review/` | 512 个文件约 69.73 MiB，其中 397 个未跟踪。部分是被已跟踪文档引用的原始报告 | 先处理 F03，再把大工件与审阅正文分开管理。保留 `references/`、模板、重放说明和验收摘要 |
| G06 | `local/records/` | 约 6.4 GiB。抽查指定工件类型且大于 500,000 字节的文件，发现 61 组相同内容、223 份额外路径。排除硬链接后，重复逻辑大小约 491 MiB | 只建议建立按摘要检索的归档。保存运行批次、原路径、文件大小和摘要，核对恢复结果后再逐项决定。不能据此推断可释放 491 MiB |
| G07 | `local/records/semantic-26-3-20261216-235047/official.AppImage` 与同目录 `image/FreeCAD.AppImage` | 两条路径的 inode 均为 92754234，摘要与 `backend/sandbox/runtime-lock.json` 的 ARM64 条目一致 | 两者是同一份数据的硬链接，保留。移除任一路径都不会释放约 697 MB 镜像空间 |

### G05 需要逐批查看的未跟踪资料

下表是 `docs/qa/code-review/` 中五个大目录的原始占用，不能将整目录大小算作清理收益。

| 目录 | 文件数 | 容量 | 重点与处理界限 |
|---|---:|---:|---|
| `2026-12-12-17657d3-owen-cnc-fdm-journeys/` | 174 | 46.35 MiB | 将 G-code、有限元输出和交付包按运行归档。保留原生模型、工程证据和发布清单之间的对应关系 |
| `2026-12-12-c4931de-cadtest-audit/` | 93 | 8.99 MiB | `close` 与 `followup` 的 `probe-contracts.json` 完全相同。保留两轮记录和 `REPLAY.md`，可共用同一份只读内容 |
| `2026-12-12-c4931de-text-to-cad/` | 107 | 8.51 MiB | 区分输入包、导入件、适配件。同名或外观相同不足以证明重复 |
| `2026-12-05-17657d3-codex-project-baseline/` | 12 | 2.46 MiB | 保留基线摘要和原始测试结果的可追溯位置 |
| `2026-12-02-17657d3-independent-native-work-order/` | 5 | 1.28 MiB | 先验证压缩包可恢复且内容齐全，再判断展开副本是否可合并 |

主项目非忽略文件按 SHA-256 比对，在排除空文件后得到 51 组相同内容，合计 82 份额外副本、约 2.42 MiB，均在 `docs/`。其中已跟踪部分仅约 75 KiB。对照输入和输出恰好相同，有时正是未发生意外改动的证据。优先恢复引用和归档完整性，避免只为节约这部分空间改写历史报告。

## H　明确保留和暂缓退役的范围

| 编号 | 路径或对象 | 实际依赖与保留原因 |
|---|---|---|
| H01 | `backend/app/workflows/{agent_v2,definitions,activities,model_job_policy}.py`、`backend/app/workflows/handlers/legacy_modeling.py` | V1 和 V2 队列都在注册。`agent_v2.py:1502` 通过 Temporal 补丁区分历史决定。保留工作流名称、补丁、Activity 接口、旧工件和回放样例 |
| H02 | `backend/app/agent/{orchestrator,planner,durable_planner,solid_design,recovery}.py`、`backend/app/validation/requirement_binding.py`、`backend/app/workflows/local.py`、`backend/app/storage/{local_runs,postgres_runs}.py` | 有基准评测、历史恢复、旧工作流或兼容测试依赖。可单独评估隔离，禁止整目录删除。新自然语言任务继续走 `plan_requirements`，不得用旧语义逻辑作为失败回退 |
| H03 | `frontend/src/services/engineeringService.ts`、`backend/app/api/error_messages.py`、`backend/app/workflows/activities.py` | `docs/architecture/module-boundaries.md:49` 明确保留兼容导出，部分测试仍从原模块导入。新消费者继续使用正式的业务接口 |
| H04 | `backend/app/freecad/{state_projector,topology,native_references,parameter_probe}.py`、`backend/app/workflows/handlers/parameter_probe.py`、`backend/sandbox/freecad_parameter_probe.py` | 部分文件经 Docker COPY 改名后在 FreeCAD 进程加载。参数试算分别承担契约、租约调度和内核运行，必须维持执行隔离 |
| H05 | `backend/app/freecad/{api_catalog,capabilities}.json`、`backend/sandbox/{runtime-lock.json,runtime-requirements.txt,freecad_build_verify.py}`、`backend/examples/`、`backend/app/dfm/default_*.json` | 被模型工具、构建检查、运行时探针、示例检索或 DFM 初始化读取。生成属性和文件体积均不能作为删除理由 |
| H06 | `backend/alembic/versions/`、`backend/app/migrations/legacy_import.py`、`backend/scripts/{migrate_legacy_control_plane,reconcile_control_plane_identities}.py` | 历史升级、隔离身份和迁移恢复需要。0034 会归档旧插件表。批量身份脚本可能另有运维调用，确认前保留 |
| H07 | `backend/requirements*.lock`、`backend/requirements*.txt`、`.python-version`、`.node-version` | 保留生产与 CI 锁文件。`rtree` 支持网格空间查询，`python-multipart` 服务上传，`asyncpg` 由驱动加载，`aiosqlite` 支持本地存储。Docker SDK、TF-IDF、模型兼容客户端及开发测试依赖均有消费者 |
| H08 | `setup.sh`、`start-web.ps1`、`backend/Dockerfile.reuse-dependencies`、`frontend/Dockerfile`、`deploy/tencent/Dockerfile.frontend`、两套 Compose 与 Nginx 配置 | 辅助启动器仍有部署测试，只支持部分调试场景。其余文件分别支持离线镜像复用、源码构建、已验证产物打包、宿主机代理和容器内代理 |
| H09 | `frontend/qa/`、`backend/app/monitor_assets/`、`scripts/local_bridge.py`、`backend/app/integrations/local_bridge_client.py`、`backend/scripts/{probe_control_plane,probe_provider,reliability_report}.py`、`deploy/tencent/{check-inflight,fetch-geometry,verify-cloud,verify-persistence}.py` | 存在独立页面、监控进程、本地交付、手动探针或发布验收入口。未确认外部调用频率，先登记用途，不能凭主应用无导入删除 |
| H10 | `docs/architecture/{modules,legacy-imports,ci-tests,ci-live-cases}.json`、`docs/qa/code-review/references/`、`docs/verification/`、Python 包内的 `__init__.py` | 架构和 CI 校验、历史验收或包加载依赖这些文件。导入改变后只清除确已消失的旧豁免，保留仍有效的记录 |
| H11 | `local/evaluation/`、`local/private/`、`data/`、`backend/data/`、`backend/.env`、`.git/` | 独立评测工程约 596 MiB，含独立题库与 HTTP/WebSocket 适配器。私有备份约 3.4 GiB。数据库路径受启动目录与配置影响，两处数据目录均不能视为冗余。所有这些目录均排除在自动清理之外 |

## 清理前核验与后续验收

涉及的主要功能域为 01–03 身份、项目与界面，04–10 需求、建模、恢复、编辑与预览，12–16 验收、规则、候选、历史与权限，19–20 文件与本地交付，23–24 接口、可靠性与部署。域编号依据 `docs/qa/code-review/references/feature-test-map.json`。

| 证据层 | 已做的核验 | 结果与限制 |
|---|---|---|
| 逻辑 | 直接调用 `backend/tests/test_code_analyzer.py` 中 34 个测试函数 | `PASS`，原实现 34/34 通过。只在内存把旧方法替换为调用即报错的检查后，31/31 个进程内用例通过，3 个子进程用例仅验证原实现 |
| 逻辑 | 绑定空检索器真实签名、提取实际聊天参数、用模拟报告调用 `compare_reports` | `FAIL`，复现 A01 和 A04。模拟结果用于定位逻辑缺陷，不代表真实模型或几何验收 |
| 逻辑 | Ruff 0.12.11 无缓存检查、TypeScript 6.0.3 内存诊断 | Ruff 有 159 条线索，其中未用导入 118 条、重定义 31 条、未用局部变量 10 条。前端应用类型诊断为 0。静态线索不等于批准删除 |
| 契约 | `scripts/architecture/check_boundaries.py`、`scripts/architecture/validate_feature_map.py`、`scripts/ci/check_policy.py` | `PASS`，功能映射覆盖 22 域、410 个引用路径。仓库中仍有显式历史豁免 |
| 运行时配置 | 两份沙箱构建文件与腾讯云镜像核验脚本映射对照 | `CONTRACT_ONLY`，51 项一致。未构建或启动镜像 |
| 文档 | 新增本文前扫描 130 份 Markdown、978 处本地引用 | `FAIL`，68 处失效，涉及 63 个目标。另有 F03 所列仅在当前工作区存在的目标 |
| 服务、运行时及产品 | 完整测试、依赖重装、前端构建、浏览器、PostgreSQL、Temporal、真实模型、FreeCAD 和生产环境 | `SKIPPED`，本阶段未执行。没有据此宣称清理后已通过产品验收 |

### 分批实施的验证原则

1. 按编号分批实施，删除、行为修复、事务重构、档案整理分别提交。实施前重新检查基准后的改动及仓库外依赖。暂缓项保持原样。
2. B、C、D 先做定向回归，再核对架构边界、功能映射、CI 策略、前端类型和构建。保留既有测试覆盖，不能靠删测试消除告警。
3. A、E 涉及自然语言建模和验收时，补齐同义表达、连续修改、局部撤销、正确与错误工件对照、旧历史回放及真实模型验证。保留实际响应模型标识，分别记录通过、误拒、漏验、未验证和跳过项。
4. 触及沙箱或发布配置时，核验非特权、断网、只读根文件系统下的真实工件和运行时版本。仅检查元数据的平台单独列出。
5. F、G 先建立原路径、内容摘要、批次与恢复位置清单，再抽样恢复并核对链接。未跟踪文件无法依靠 Git 恢复，原件未核实前不移除。出现证据缺失、回放差异或权限变化时停止该批次，回退相应变更。
