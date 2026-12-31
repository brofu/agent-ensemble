# agent-ensemble

关于 agent ensemble（多 agent 协作系统）的架构笔记。

**Agent ensemble**：由一个 coordinator 带领一组 subagent、共享沙箱和记忆、对外表现为单一身份的多 agent 系统。这个叫法来自 METR 在 2026-12-22 发布的两份 Anthropic 评估报告。

- [架构梳理](docs/architecture.md)：组件、数据流、监控层次、已知问题，以及自己实现时的建议

## 资料来源

- METR，[Independent Assessment of Plausible Worst-Case Misalignment in Anthropic Models](https://metr.org/blog/2026-12-22-anthropic-alignment-assessment/)
- METR，[Independent Assessment of Anthropic's Agent Control and Monitoring Systems](https://metr.org/blog/2026-12-22-anthropic-control-assessment/)
- Anthropic，[December 2026 Alignment Risk Update](https://www.anthropic.com/dec-2026-alignment-risk-update)

本仓库是基于公开资料的个人整理，与 METR 和 Anthropic 无关。
