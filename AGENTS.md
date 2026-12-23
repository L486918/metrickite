# MetricKite

## Agent skills

### Issue tracker

MetricKite 使用 [GitHub Issues](https://github.com/L486918/metrickite/issues) 管理 Spec 与开发任务。目标仓库为 `L486918/metrickite`。优先使用已连接的 GitHub 工具，缺少操作时使用已登录的 GitHub CLI 或网页。仓库公开，发布前移除本机路径、凭据和非公开数据。

- 用户要求预览或评审时，只展示草案。发布前检索已有 Issue，核对来源、标题和范围。重试时复用已创建的 Issue，只补齐缺失的任务和关系。
- `$to-spec` 按技能模板整理需求，核对验收边界。发布时建立一张 `[Spec]` 开头的父 Issue，添加 `ready-for-agent`，返回链接。Spec 用于跟踪范围，不作为可领取的开发任务。
- `$to-tickets` 读取来源 Issue 全文与评论或用户指定的本地 Spec。先展示编号、交付成果与直接阻塞关系，用户确认拆分后再发布。检查依赖无环，先建前置任务，每个可独立验收的任务单独创建一张 `[Ticket]` 开头的 Issue，写明交付行为和可勾选的验收条件。
- 有对应的 Spec Issue 时，使用 GitHub 原生子 Issue 关系关联任务。保留父 Issue 的正文、标签和开关状态。仅有本地 Spec 时不虚构父编号。
- 若 B 依赖 A，在 B 上设置原生 **Blocked by A**。父子关系只表示范围。使用 GitHub REST 时，目标路径用 Issue 编号，`sub_issue_id` 和 `issue_id` 用对应 Issue 的数值 ID。连接器不支持时优先改用 GitHub 网页。原生关系确实不可用时，在任务正文的 **Blocked by** 中列出前置 Issue 链接并说明未同步项。
- 发布后回读真实编号、标签、父子关系与依赖方向，返回链接及当前可领取列表。部分失败时报告未完成项，避免重复发布。

### Triage labels

同一时间最多保留一个工作状态。切换状态时保留优先级和其他无关标签。

| 标签 | 含义 |
| --- | --- |
| `needs-triage` | 问题范围、优先级或验收条件待梳理 |
| `needs-human` | 需要人工决策或补充信息 |
| `ready-for-agent` | 描述已明确。已确认并发布的 Spec 与 Ticket 默认使用此标签，任务仍需检查前置依赖 |
| `in-progress` | 已有人或 Agent 领取，避免重复执行 |
| `P0` | 核心优先级 |
| `P1` | 后续优先级 |

按用户确认的拆分给每张任务添加至多一个优先级标签。未定优先级时保留未分级状态。只有开放、未领取、标为 `ready-for-agent` 且所有前置任务均已完成的开发任务可以领取。先处理可领取的 `P0`，再处理 `P1`。被取消或未解决的前置任务需复核。实际领取前重新检查负责人、状态与阻塞关系，领取后切换到 `in-progress`。创建或标记任务本身不启动开发。
