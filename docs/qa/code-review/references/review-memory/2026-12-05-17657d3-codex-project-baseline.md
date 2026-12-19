# 工单发布身份和模型库隔离 · 2026-12-05

Codex 独立验收编号为 `codex-project-baseline`。本地 `main` 的 HEAD 为 `17657d37ef63474d41f2267e2c284c18f812522c`。包括本地工作树，最终源码清单摘要为 `103727f9f438fea729278281035423739ac1a4ef1d27ac233465463ebe741a0a`。相对 HEAD 有 161 个修改、581 个删除和 65 个未跟踪的非历史 QA 目录文件。见[基线报告与完整逐项记录](../../../../../docs/qa/code-review/2026-12-05-17657d3-codex-project-baseline.md)。

- 功能域 14、19、23。用 `work_order_acceptance.py` 创建一条失败发布和一条成功发布，再将同一 ZIP 和成功或失败发布身份分别送入 `backend/benchmark/work_order.py::case_report`。两个调用均成功，输出发布身份随输入改变，属于已复现的工单归因缺陷。在线发布与下游 FCStd/STEP 重开都有独立真实证据。
- 功能域 05、06、24。`backend/tests/postgres/test_model_jobs.py` 的领取跨同一模型库队列，和并发套件需要不同的 `CAD_MODEL_JOB_TEST_DATABASE_URL`。单独分配后 17 项全部通过。历史升级测试还需空白迁移库。最终 PostgreSQL 事务与升级套件整体 132 项通过。
- 本轮真实环境包括 PostgreSQL、MinIO、Temporal、浏览器、沙箱、FreeCAD 及选定工程工具。真实付费模型、线上承载和实际机床交付仍无本批次证据。
