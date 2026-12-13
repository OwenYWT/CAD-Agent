# WordsWave · AI Native CAD

面向硬件工程的自然语言 CAD 工作区。用户描述设计或局部修改需求，AI 规划方案、编写建模代码并根据执行和测量结果修复。CAD 内核在隔离沙箱中执行和测量，用户可预览模型、编辑参数、审阅版本并导出文件。

GitHub 仓库为 <https://github.com/OwenYWT/CAD-Agent>，主分支为 `main`。

## 项目模块

- `frontend/src/` 使用 React、TypeScript 和 Three.js 实现对话、模型预览、参数编辑与版本审阅。
- `backend/app/api/` 和 `backend/app/services/` 通过 FastAPI、WebSocket 管理项目、云文档、任务和交付。PostgreSQL 保存业务数据，MinIO 保存模型与报告。
- `backend/app/agent/` 和 `backend/app/freecad/` 负责需求理解、规划和代码生成。Temporal 工作流入口为 `backend/app/workflows/agent_v2.py`。
- `backend/sandbox/` 隔离运行 FreeCAD、CadQuery 和工程计算工具。`backend/app/validation/` 核验几何证据，区分通过、明确错误与无法验证。

本地评测放在 `local/evaluation/`，验收与发布记录放在 `local/records/`，私有备份放在 `local/private/`。`local/` 不提交、不打包。

## 腾讯云部署

- 生产站点为 `https://www.wordswave.ai`，SSH 主机为 `root@129.226.74.100`，使用本地授权私钥登录。
- Docker Compose 项目名为 `cad-native`，配置见 `deploy/tencent/compose.yml`。服务器发布目录为 `/www/releases/<版本>/source/deploy/tencent/`，备份位于 `/www/backups/<版本>/`。
- 发布前核对在途任务和备份，保留线上环境配置与模型密钥。发布后检查 `docker compose -p cad-native ps` 和 `https://www.wordswave.ai/ready`。
