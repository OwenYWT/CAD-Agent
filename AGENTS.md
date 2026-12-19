# WordsWave · AI Native CAD

面向硬件工程的自然语言 CAD 工作区。用户描述设计或局部修改需求，AI 规划方案、编写建模代码并根据执行和测量结果修复。CAD 内核在隔离沙箱中执行和测量，用户可预览模型、编辑参数、审阅版本并导出文件。

GitHub 仓库为 <https://github.com/OwenYWT/CAD-Agent>，主分支为 `main`。

## 项目模块

- `frontend/src/` 使用 React、TypeScript 和 Three.js 实现对话、模型预览、参数编辑与版本审阅。
- `backend/app/api/` 和 `backend/app/services/` 通过 FastAPI、WebSocket 管理项目、云文档、任务和交付。PostgreSQL 保存业务数据，MinIO 保存模型与报告。
- `backend/app/agent/` 和 `backend/app/freecad/` 负责需求理解、规划和代码生成。Temporal 工作流入口为 `backend/app/workflows/agent_v2.py`。
- `backend/sandbox/` 隔离运行 FreeCAD、CadQuery 和工程计算工具。`backend/app/validation/` 核验几何证据，区分通过、明确错误与无法验证。

本地评测放在 `local/evaluation/`，验收与发布记录放在 `local/records/`，私有备份放在 `local/private/`。`local/` 不提交、不打包。

## 自然语言建模与验收

- 用户原话、问答、显式操作、选中对象和基准修订是设计输入。AI 结合完整上下文维护版本化需求，记录稳定的零件、特征和要求标识、来源、替换与撤销关系。历史要求仅供追溯，只有当前有效要求参与建模和验收。区分用户要求、参考资料、实测事实与设计假设。
- 自然语言的交付意图、尺寸含义、零件归属、特征增删、保留范围、澄清和验收条件交由 AI 判断。前端、服务端、工作流、编译器及修复器均不得通过正则、关键词、特例或模板重新解释用户原话、篡改方案或跳过 AI。不得为单个评测样例增加语义规则。
- AI 自主选择建模策略。显式参数编辑、历史恢复和明确选择的结构化操作按授权执行。保留类型、单位、范围、引用、版本、权限、执行隔离、资源、文件完整性和 CAD 内核校验。不得让模型签发执行权限或伪造测量证据。
- 独立验收先依据原话和基准核对最新需求覆盖，冻结测量条件，再结合实际工件、几何测量与视图逐项复核。需求冲突返回需求阶段，明确的模型偏差才授权几何修复。证据不足须标记未验证或请求澄清，禁止自动通过。修复不得改动验收目标。
- 修改上述路径时，用同义表达、连续修改、局部撤销和正确与错误工件对照验证。记录历史回归、真实 AI 建模、误拒、漏验和修复结果，区分模拟、实测及跳过项。保留 Temporal 已发布历史和旧工件可读性。

## 模型与 CAD 运行时

- 规划、工具调用、代码生成、修复与视觉复核统一使用 DeepSeek 官方 `deepseek-flash`。本次核对对应 V4.1-Flash-1214。别名可能随供应商升级，评测记录保留实际响应中的模型标识。不得回退到 Kimi。密钥只通过本地私有配置或密钥管理注入，禁止写入仓库和测试报告。
- 沙箱的 FreeCAD 版本与分架构校验和以 `backend/sandbox/runtime-lock.json` 为准。升级时同步核对 Dockerfile、命令行启动、原生 API 目录、历史文件兼容、STEP 单位与几何回归。交付验证使用非特权、断网、只读根文件系统，分别记录实际运行的平台与仅核对过发布元数据的平台。
- 版本化设计需求和历史兼容边界见 [设计状态与验收](docs/architecture/design-state.md)。旧协议只服务于在途工作流、历史恢复和已有录制用例，不得作为新任务的失败回退。

## 腾讯云部署

- 生产站点为 `https://www.wordswave.ai`，SSH 主机为 `root@129.226.74.100`，使用本地授权私钥登录。
- Docker Compose 项目名为 `cad-native`，配置见 `deploy/tencent/compose.yml`。服务器发布目录为 `/www/releases/<版本>/source/deploy/tencent/`，备份位于 `/www/backups/<版本>/`。
- 发布前核对在途任务和备份，保留线上环境配置与模型密钥。发布后检查 `docker compose -p cad-native ps` 和 `https://www.wordswave.ai/ready`。
