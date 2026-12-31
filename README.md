# agent-ensemble

关于 agent ensemble（多 agent 协作系统）的架构笔记。

**Agent ensemble**：由一个 coordinator 带领一组 subagent、共享沙箱和记忆、对外表现为单一身份的多 agent 系统。这个叫法来自 METR 在 2026-12-22 发布的两份 Anthropic 评估报告。

- [架构梳理](docs/architecture.md)：组件、数据流、监控层次、已知问题，以及自己实现时的建议

## 资料来源

- METR，[Independent Assessment of Plausible Worst-Case Misalignment in Anthropic Models](https://metr.org/blog/2026-12-22-anthropic-alignment-assessment/)
- METR，[Independent Assessment of Anthropic's Agent Control and Monitoring Systems](https://metr.org/blog/2026-12-22-anthropic-control-assessment/)
- Anthropic，[December 2026 Alignment Risk Update](https://www.anthropic.com/dec-2026-alignment-risk-update)

本仓库是基于公开资料的个人整理，与 METR 和 Anthropic 无关。

## V0 开发进度

- [x] 1. 内核骨架：任务、状态机、记录、命令行
- [x] 2. 沙箱服务：统一接口、Docker 实现、出口代理
- [x] 3a. 记忆服务：保存会话
- [x] 3b. Harness 程序：接上 Claude Agent SDK、沙箱工具和任务工具
- [x] 3c. 内核调度：发放和回收凭证，在容器里启动 harness
- [x] 4. 预算和验收：每个任务一个限额 key；在全新沙箱里检查，通过才算完成
- [ ] 5. 全程联调

目前任务能从提交走到验收通过，但只用假模型测过。LiteLLM 和三个服务要手工配置，见 `tests/test_e2e.py`；第 5 步会用 Docker Compose 配好。

## 试用

```bash
uv sync
uv run ens serve                              # 终端一：启动内核
uv run ens new "导出 CSV" --budget 5          # 终端二；可加 --lead / --worker 选模型档位
uv run ens contract T1 > contract.json        # 补上 acceptance 后：
uv run ens contract T1 --set contract.json
uv run ens approve T1
uv run ens status T1                          # 状态、花费和验收结果
uv run ens accept T1                          # 人工项：通过，或 ens reject T1 "意见"
uv run ens fetch T1 ./out                     # 取回产物
uv run python -m agent_ensemble.sandbox       # 沙箱服务
uv run python -m agent_ensemble.memory        # 记忆服务
uv run pytest                                 # 运行测试，沙箱部分需要 Docker 和 python:3.13-slim 镜像
uv run pytest -m 'not docker'                 # 只跑不需要 Docker 的测试
```

验收项的格式（程序项在 `/workspace` 里执行，退出码 0 为通过；没有产物时也能通过的项不会被批准）：

```json
{
  "goal": "写 add 函数",
  "acceptance": [
    {"id": "tests", "kind": "program", "description": "测试通过", "command": "python -m pytest -q test_add.py"},
    {"id": "readable", "kind": "human", "description": "代码易读"}
  ],
  "check_files": {"test_add.py": "from add import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"}
}
```

`check_files` 是检查用的文件，验收时覆盖同名的产物。
