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

目前任务能从提交走到验收通过，但只用假模型测过。全部服务用 Docker Compose 一条命令启动。

## 先用假模型检查安装

不需要 API key，不花钱：用真实的全套服务走一个示例任务，只有模型是按剧本演的（不管目标写什么，都是“写一个 add 函数”），输出里的花费是模拟的。需要下面“试用”里的 Docker 和 uv。

```bash
export ENS_HOME=~/.agent-ensemble-mock   # 模式定下后不能换，和真实数据分开
uv run ens up --mock
uv run ens new "写一个 add 函数" --budget 5
uv run ens draft T1
uv run ens approve T1
uv run ens status T1                     # 多看几次，直到出现“待你判定”
uv run ens accept T1
uv run ens fetch T1 ./mock-out
uv run ens down
```

`status` 里应能看到：Run 1 故意把加法写成减法，验收不通过；Run 2 改对后通过，等你判定。和真实部署共用本机 8700 端口，另一套在运行时先停掉，或用 `ENS_KERNEL_PORT` 换一个。试完回到真实模式前先 `unset ENS_HOME`。

## 试用

需要一台装了 Docker（引擎 28 以上，含 Compose）的 Linux 或 macOS（含 Apple 芯片）机器、[uv](https://docs.astral.sh/uv/) 和一个 Anthropic API key。Linux 上当前用户要能不加 `sudo` 运行 `docker`。

```bash
git clone <本仓库> agent-ensemble && cd agent-ensemble
export ANTHROPIC_API_KEY=...        # 不设会提示输入（不回显）
uv run ens up                       # 启动；首次要构建和下载镜像，需要几分钟
```

然后走一个任务：

```bash
uv run ens new "写一个 add 函数" --budget 5   # 可加 --lead / --worker 选模型档位
uv run ens draft T1                           # 模型起草契约，花费计入任务
uv run ens draft T1 "意见"                    # 按意见修改；也可以用 ens contract T1 [--set 文件] 手改
uv run ens approve T1                         # 批准
uv run ens status T1                          # 查看状态、花费和验收结果
uv run ens accept T1                          # 验收人工项：通过，或 ens reject T1 "意见"
uv run ens fetch T1 ./out                     # 取回产物
uv run ens down                               # 停止，数据保留
```

- 对外只开放本机的 `127.0.0.1:8700`。上游 key 只交给 LLM Proxy。再次运行 `ens up` 是安全的；换 key 用 `uv run ens up --key`。
- 镜像共约占 10 GB 磁盘。
- 数据在 `~/.agent-ensemble`（可用 `ENS_HOME` 改；内核库、产物、会话库、凭证）和 Docker 卷 `agent-ensemble_pgdata`（花费记录）。
- 彻底删除：`uv run ens down` 之后运行 `docker volume rm agent-ensemble_pgdata`，删掉 `~/.agent-ensemble`，再用 `docker image rm` 删除 `ens-*`、`litellm/litellm`、`postgres` 镜像。

做网页的任务用 `--profile web`：沙箱里有 Playwright 和浏览器，验收项可以真的打开页面操作。

### 网页界面

```bash
uv run ens web              # 打印并打开一次性登录链接（60 秒内有效，只能用一次）；--no-open 只打印
```

网页上可以新建 project、和前台对话、批准或要求修改契约、判定人工项、答复提问、调预算、取消和重开任务、看时间线和产物（网页类产物在隔离的框里预览）；带入已有项目、手改契约 JSON、看改动仍用命令行。仪表盘按 project 或全部列出任务的状态、进度、花费和时间；token 用量目前不采集，显示“暂无数据”。登录有效 7 天，内核重启后需要重新运行 `ens web`。只能用 `127.0.0.1` 或 `localhost` 访问。

### 在已有项目上改

```bash
uv run ens new "给 CLI 加 --json 输出" --budget 5 --input ~/code/myproj --context docs/cli.md
uv run ens draft T1                                  # 之后和上面一样：approve、status、accept
uv run ens diff T1                                   # 相对带入内容的改动
uv run ens diff T1 --output T1.patch                 # 看过没问题后：cd ~/code/myproj && git apply <补丁>
```

- 带入的是一份副本，原目录不会被写。git 仓库里取已跟踪的和未忽略的文件（含未提交的改动），否则取全部；都不含 `.git`。上限 100 MB、2 万个文件；文件名像凭证的（`.env`、`*.pem`、`id_rsa` 等）不带。带入的内容会发给模型。
- 交付的是整个工作目录（去掉 `.git`、`node_modules` 等安装目录和缓存），沙箱里不带项目的依赖。
- 验收项加 `"regression": true` 表示“原来就通过，改完仍要通过”：批准前要在原项目上通过，其余程序项在原项目上必须不通过。
- 原目录是某个 git 仓库的子目录时，在仓库根运行 `git apply --directory=<子目录>`。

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

## 订阅模式（实验，仅限本人）

用你自己的 Claude 订阅做验证，代替 API key。默认关闭，发布前可能移除。Anthropic 的文档没有明确写到可以把订阅用在自制的调度工具上，是否使用请自行判断；不要给别人用，也不要共享凭证。

```bash
claude setup-token                        # 用官方 Claude Code 得到订阅登录凭证
export ENS_HOME=~/.agent-ensemble-sub     # 模式定下后不能换
uv run ens up --subscription              # 从 CLAUDE_CODE_OAUTH_TOKEN 读，没有就提示输入；--key 更换
```

之后的命令和“试用”相同，停止用 `uv run ens down`。需要 Docker Compose 2.24.4 以上。

- 会消耗订阅额度。`status` 里的花费是按 API 价格折算的模拟值，预算也按它扣。
- 凭证只由 harness 里的官方 CLI 使用；本项目的网关只计量和放行，原样转发请求头，不保存、不记录。凭证存在 `ENS_HOME/secrets/claude-oauth-token`（仅本人可读）。
- 上游响应头里如果有订阅用量比例（格式没有官方文档），自 `ens up` 起涨了 2 个百分点就暂停新请求，`--max-usage` 可改，重新运行 `ens up` 重新起算。没有这类响应头时刹车不起作用，`status` 会显示“未知”。

## 开发和测试

```bash
uv sync
uv run ens serve                              # 不用 Compose，只在本机启动内核
uv run python -m agent_ensemble.sandbox       # 沙箱服务
uv run python -m agent_ensemble.memory        # 记忆服务
uv run pytest                                 # 全部测试，需要 Docker 和 python:3.13-slim 镜像
uv run pytest -m 'not docker'                 # 只跑不需要 Docker 的测试
```
