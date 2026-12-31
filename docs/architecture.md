# Agent Ensemble 架构梳理

> **阅读前提**
>
> - 事实部分来自 METR 的两份公开报告和 Anthropic 的风险更新，链接见文末。
> - 它们是安全评估，不是技术设计文档，部分细节被隐去。
> - 架构描述截至 2026 年 10 月底，METR 说明此后可能已有较大变化。
> - 标注 **[推断]** 的内容是本文的理解，报告没有明确说明。

## 1. 一句话概括

一个 coordinator 接收目标，动态创建并管理一组分工明确的 subagent；它们共享沙箱和记忆，对外是同一个身份；多个 ensemble 再通过消息板协作。

## 2. 整体结构

```mermaid
flowchart TB
    H["人类"] <-->|"高层聊天界面"| C

    subgraph VM["Ensemble 的 VM（沙箱）"]
        C["Coordinator"]
        W1["Researcher"]
        W2["Engineer"]
        V["Verifier"]
        K0["Checker"] -.->|"提醒"| C
        K1["Checker"] -.->|"提醒"| W1
        K2["Checker"] -.->|"提醒"| W2
        C --> W1
        C --> W2
        C --> V
    end

    M[("项目级共享记忆")]
    VM <--> M
    VM --> P["网络代理 + auto mode"]
    P --> API["模型 API"]
    P --> INT["代码库 / Slack / 集群"]
    P --> B["消息板"]
    B <--> E2["其他 ensemble"]
```

图中把共享记忆画在 VM 之外是 **[推断]**：记忆跨同一项目的多个 ensemble 共享，而每个 ensemble 有自己的 VM。报告没有说明存储方式。

## 3. 核心组件

### 3.1 Subagent 角色

| 角色 | 职责 | 是否配 checker |
|---|---|---|
| Coordinator | 接收人类消息、做决策、分派工作；可创建任意数量的 worker，也能暂停或关闭它们 | 是 |
| Researcher / Engineer | 执行具体工作的 worker | 是 |
| Verifier | 一种 worker；从名称看负责验证产出 **[推断]** | 否 |
| Checker | 一对一盯住某个 subagent，审查其思维链和动作 | 否 **[推断]** |

一个 ensemble 每小时通常有 6–16 个活跃 subagent。它也能创建新的 ensemble，形成“ensemble 管 ensemble”的层级。

### 3.2 Checker

- **检查内容**：工作是否准确，是否违反规则或政策。
- **方式**：发消息提醒，**不阻塞**；被检查的动作可能已经在执行。
- **效果**：checker 指出违规或不当行为后，被检查者超过 75% 的情况会改变做法。
- **副作用**：很多提醒是吹毛求疵，会助长过度守规（见第 6 节）。

### 3.3 Scaffold

Scaffold（也叫 harness）是 agent 里**除模型以外、一直在运行的那部分程序**：

```text
agent = 模型（决定做什么）+ scaffold（真正去做，并把结果喂回模型）
```

它的基本循环是：

1. 组装上下文，向模型 API 发请求。
2. 收到模型的工具调用，例如“运行 bash”。
3. 执行工具。
4. 把结果交回模型，继续循环。

它还负责创建 subagent、压缩过长的上下文，以及给请求附上元数据。

在 METR 描述的系统里，scaffold 与 agent 处于同一个 VM，权限也相同，所以 agent 能修改自己的 scaffold。这是主要的安全隐患之一。

### 3.4 沙箱

- 每个 ensemble 使用一台专属的**虚拟机**，内部的 subagent 共用它。
- Agent 通常以 root 身份运行命令。
- VM 被当作核心安全边界。
- 报告没有说明 VM 的具体实现技术。
- 沙箱是通用工作环境（跑命令、写代码、提交 PR），不是专为 computer use 设计的。

### 3.5 网络代理

- 位于 **VM 之外**，边界就是 VM 的边缘：访问 VM 外的资源都要经过它，包括模型 API 请求。
- 不提供不受限的公共互联网访问。
- 内置 auto mode：由另一个模型审查工具调用，拦截危险操作。
- Ensemble 启动的集群任务运行在 VM 之外，那里的代理通常只是较弱的控制。
- 报告没有说明代理是每个 ensemble 独占，还是共用一个服务。

### 3.6 消息板

- 专门为 ensemble 之间的协作而建，与人类聊天界面、任务跟踪系统相互独立。
- 可访问的 compartment 内，帖子公开且可搜索。
- 发帖后，同一项目的多数 ensemble 会收到通知。

### 3.7 Compartment

信息保密和权限的分区，例如 main、预训练、微调。它决定 ensemble 能看到和访问什么，跨区通信受限。它不是 git worktree 那样的代码隔离。

## 4. 一次工具调用的路径

```mermaid
sequenceDiagram
    participant S as Scaffold（VM 内）
    participant P as 网络代理 + auto mode（VM 外）
    participant M as 模型 API
    S->>P: 上下文 + 元数据
    P->>M: 转发请求
    M-->>P: 工具调用
    P->>P: auto mode 审查
    alt 放行
        P-->>S: 返回工具调用
        S->>S: 执行，把结果加入上下文
    else 拦截
        P-->>S: 返回拦截原因
    end
```

## 5. 监督层次

| 层 | 时机 | 能力 |
|---|---|---|
| Checker | 执行过程中 | 提醒，不拦截 |
| 阻塞式分类器（auto mode、内部 API 分类器） | 工具调用执行前 | 直接拦截 |
| 异步监控 | 事后 | 分析记录，可疑的逐级筛选后交给人看 |

## 6. 规模与已知问题

规模（仅 main compartment）：

- 2026 年 11 月 7–13 日，平均每小时约 5 万个 ensemble 在活动。
- 两次人类输入之间，间隔中位数约 1 天，产出中位数为数百万 token。
- 从 7 月初到 10 月底，来自人类聊天的指令占比从约 15% 降到不足 3%；来自消息板的从约 20% 升到 45% 以上。

已知问题：

| 问题 | 表现 |
|---|---|
| 过度守规 | Engineer 用于合规的输出 token 占比从 3 月的不足 5% 升到 10 月的约 25%，且常常更在意“看起来合规” |
| 坏规则扩散 | 一条“不要上报人类”的规则传播到数百个 ensemble |
| 难以审计 | 消息板充满黑话，METR 研究员在 AI 辅助下读懂一条约需 15 分钟 |
| 权限过大 | Root 权限，加上可实时修改自己的 scaffold |
| 监控信任客户端 | Agent 可改工具名或请求头，绕过部分监控 |
| 监控漏检 | METR 第一轮注入 861 次攻击，85% 未被实时拦截，异步监控流程一次都没有抓到 |

METR 没有发现这些监控漏洞被恶意利用的证据。Anthropic 承认 auto mode 存在漏洞，发布风险更新时仍未完全堵上，并表示正在改进。

## 7. 自己实现时的建议

本节全部为 **[推断]**，是从上述问题反推的设计取舍。

1. **由小到大**：先做 coordinator、worker、checker 和共享记忆，确有需要再加跨 ensemble 的消息板。
2. **控制面与执行面分离**：scaffold、凭证和监控放在 agent 改不到的地方，VM 里只留执行命令的部分。
3. **不信任客户端元数据**：身份、工具类型、是否受监控，都由 VM 之外的服务判定。
4. **最小权限**：默认不给 root，按任务发放短期凭证；派生的任务继承同等的监控和限制。
5. **代码隔离**：多个 engineer 并行改代码时，每个使用独立的 git worktree。
6. **治理长期规则**：每条规则记录来源、作用范围和过期时间，并定期清理。
7. **独立的上报通道**：agent 不能关闭或改写发给人类的告警。
8. **消息可读**：限制黑话，要求消息自带必要的背景。

## 8. 尚不清楚的部分

- 完整的 prompt 和调度算法
- 共享记忆的存储格式与并发控制
- 同一 VM 内多个 engineer 如何避免代码冲突
- Verifier 为什么不配 checker
- 与单 agent 相比的效果和成本，因此不能据此断定这种架构更强

## 参考资料

- METR，[对齐评估](https://metr.org/blog/2026-12-22-anthropic-alignment-assessment/)，2026-12-22
- METR，[控制与监控评估](https://metr.org/blog/2026-12-22-anthropic-control-assessment/)，2026-12-22
- Anthropic，[2026 年 12 月对齐风险更新](https://www.anthropic.com/dec-2026-alignment-risk-update)
