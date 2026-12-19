# CAD-Agent 代码审阅与回归检查

可以直接向审阅者说明范围、关注点和验收条件。审阅时记录发现和证据，修复后针对变更重新验证。

## 项目检查

在仓库根目录运行架构与功能映射检查，或单独扫描当前工作区的风险线索。

```bash
bash scripts/ci/run.sh quick architecture
python scripts/architecture/scan_review_risks.py --worktree
```

扫描结果需要人工核实。可结合[功能映射](references/feature-test-map.json)、[功能逻辑](references/feature-logic.md)、[项目架构](references/project-architecture.md)、[不变量](references/invariants.md)和[测试矩阵](references/test-matrix.md)判断影响范围。

## 指定审阅范围

默认审阅当前工作区的已暂存、未暂存和未跟踪文件。为了让多人结果可复现，推荐明确范围：

```text
审阅 origin/main...HEAD 以及当前工作区修改。
```

也可以指定提交、功能或路径：

```text
审阅 abc1234..def5678，重点检查 WebSocket 事件兼容性。
```

## 输出结论

- `PASS`：未发现实质问题，所需且可用的测试层均通过。
- `PASS_WITH_LIMITATIONS`：未发现实质回归，但真实运行时、外部服务或产品验收仍有明确限制。
- `FAIL`：发现回归、乱码、假实现、契约漂移或必要测试失败。
- `BLOCKED`：缺少取得必要证据的环境，不能声明正确。

测试证据还会区分 `PASS`、`FAIL`、`BLOCKED`、`SKIPPED`、`CONTRACT_ONLY` 和 `REAL_ACCEPTANCE`，避免把 Mock、单测或历史报告写成真实验收。

## 输出文件

审阅报告写入：

```text
docs/qa/code-review/YYYY-MM-DD-<head>-<review-id>.md
```

可复用的已验证知识写入：

```text
docs/qa/code-review/references/review-memory/YYYY-MM-DD-<head>-<review-id>.md
```

`review-id` 使用小写短横线形式并包含 Agent 或任务标识，例如 `codex-sidebar`、`claude-auth`。同名文件已存在时必须换一个 ID，不能覆盖他人的结果。
