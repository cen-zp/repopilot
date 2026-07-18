# RepoPilot 产品定义（P1 基线 + P2 功能门）

## 1. 产品一句话

RepoPilot 是一个面向服务端登记仓库的多 Agent 软件交付工作台：它把自然语言需求转换为可批准的执行计划，在受控隔离工作区中生成补丁、执行测试、完成审查，并保存可追溯的时间线和交付报告。默认体验仍使用项目自带的安全示例仓库。

## 2. 用户与核心问题

目标用户是需要展示或审查 AI 辅助开发流程的开发者、技术负责人和面试官。当前常见的“多 Agent”演示只是并行调用模型，缺少可证明的状态流转、失败语义、执行证据与人工边界。RepoPilot 要解决的是：

- 用户能看懂运行到了哪一步，而不是只看到一段聊天。
- 代码变更发生前必须有明确的人工授权，且不影响原始示例仓库。
- 测试结果、审查结论、模型用量和耗时都来自真实记录，可以复查。
- 单节点失败可从合理位置重试，而不是全部重跑。

## 3. MVP 边界

### 3.1 本期交付

1. 对项目自带的安全 `sample_repo` 输入开发需求和可选验收标准，创建一次运行。
2. Planner 读取受限的仓库摘要，输出风险、歧义和带依赖的计划。
3. Planner 计划先进入计划审批门；批准后才允许 Developer 生成候选 Diff。
4. Developer 输出待修改文件的完整内容；编排器生成 unified diff 后进入第二道 Diff 审批门，只有绑定 Artifact ID 与 SHA-256 的获批版本才会应用到隔离副本。
5. Test Agent 的命令 argv 必须完全匹配受控执行器白名单，不能执行任意 Shell；记录真实退出码、耗时和截断后输出。
6. Reviewer 综合原始需求、补丁和测试证据，输出 `approved` / `changes_requested` / `human_confirmation` 三种结论。
7. Reviewer 要求修改时，最多进行有上限的 Developer → Test → Reviewer 修正循环。
8. Reporter 生成最终交付报告；前端优先通过 SSE、断线时通过轮询显示状态卡、阶段图、时间线、补丁、测试、审查结论和用量统计。
9. 可从系统建议的安全节点重试，并保留原运行历史。
10. 无 API Key 时可用确定性 Demo Model 跑通同一编排与真实受控测试，所有模型产物显示 `SIMULATED MODEL` 标记。

### 3.2 非目标

- 不允许选择任意本地路径，不直接修改用户仓库，不提供通用远程代码执行。
- 不做微服务、多租户、账号权限、SSO、Kubernetes、分布式队列或高可用。
- 不自动提交、推送分支或创建 PR，不对原仓库做持久写入。
- 不提供任意 DAG 编辑器、自主 Agent 市场或长期记忆。
- 不声称 Demo Model 代表真实模型质量，不将模型输出当作真实测试证据。
- 不为所有语言和构建工具做通用适配；只执行每个服务端登记仓库的受控 pytest argv。

## 4. 关键产品决策

### 4.1 选择自建显式状态机

MVP 使用单体 FastAPI + SQLite + 自建显式状态机，不引入 LangGraph。单 Worker 默认内嵌，也可作为独立 OS 进程运行。理由：

- 工作流是一条固定主链加一个有上限的修正环，分支数少，小型 reducer + transition table 足够。
- 状态迁移、持久化时机和重试语义可直接在本项目中查看和测试，更适合简历演示“编排是如何工作的”。
- 减少框架升级和 checkpoint 抽象带来的集成成本，并不牺牲当前必需能力。
- 保留 `ModelProvider` 抽象；当前已用 SQLite 实现持久 job、checkpoint、attempt 与人工分支，只有出现动态并行 DAG 等新需求时才评估 LangGraph。

### 4.2 代码写入语义

“人工批准”不等于允许修改原仓库。系统只接受服务端登记的 repository ID：默认 `sample_repo` 使用 run copy，管理员登记仓库使用固定 commit worktree。计划批准只授权生成候选 Diff，Diff 批准才授权向该 run 的隔离工作区写入绑定版本；项目不会回写源仓库。

## 5. 主流程

```mermaid
flowchart LR
    A["新建任务"] --> B["Planner 生成计划"]
    B --> C{"批准计划?"}
    C -->|"拒绝"| X["终止：Rejected"]
    C -->|"批准"| D["Developer 生成候选 Diff"]
    D --> P{"批准精确 Diff?"}
    P -->|"拒绝"| X
    P -->|"批准"| E["应用获批 Diff + Test 受控执行"]
    E --> F["Reviewer 审查证据"]
    F -->|"通过"| G["Reporter 交付报告"]
    F -->|"要求修改且未超限"| D
    F -->|"需要人工"| H["等待人工批准或拒绝"]
    H -->|"批准"| G
    H -->|"拒绝"| X
    F -->|"已达迭代上限"| G
    G --> J["完成"]
```

## 6. 页面与交互

### 6.1 新建任务页

- 字段：需求（必填）、验收标准（可选）、仓库 ID。前端从安全 Catalog 动态加载 `sample_repo` 与管理员登记 worktree，仅提交所选 ID。
- 明示当前模型模式：`DeepSeek`、`OpenAI` 或 `SIMULATED MODEL`。
- 提交后进入运行详情页；创建接口快速返回 `queued`，单 Worker 完成 Planner 后进入 `awaiting_approval`。

### 6.2 运行详情页

- 顶部：运行 ID、总状态、模式标签、开始/更新时间和当前可执行操作。
- 阶段图：Planner → Plan Gate → Developer → Diff Gate → Test → Reviewer → Reporter。
- Agent 卡片：当前状态、尝试次数、耗时、最后一条事件。
- 时间线：SSE 按服务器 `sequence` 重放并触发完整详情刷新；断线自动轮询降级，显示时间、阶段、类型和摘要，不显示密钥。
- 证据区：计划、Diff、测试、Reviewer、最终报告分页展示。
- 统计：端到端历时、模型调用数、输入/输出 Token、模拟调用数与迭代数；Demo Provider 记录 0 Token，必须结合 `simulated_calls` 解读。
- 操作：只在当前状态允许时显示批准、拒绝或重试；重复写请求由后端状态前置检查返回 409。

## 7. 验收标准

### 7.1 端到端

- [ ] 启动后能对固定的内置 `sample_repo` 创建运行。
- [ ] 计划未批准时没有 patch；计划批准后有候选 Diff，但隔离副本仍与基线一致。
- [ ] 只有批准绑定 artifact/hash 的精确 Diff 后，才顺序产生真实测试、Reviewer 结论和 Reporter 报告。
- [ ] 原始示例仓库在运行前后保持不变，Diff 来自运行副本。
- [ ] 详情页能通过 SSE 看到节点变化；断线后自动轮询降级并恢复连接，刷新页面后证据仍存在。
- [ ] 故意触发的节点失败可默认从 `failed_node` 或手动选择受支持节点重试；Agent attempt 递增，旧事件和产物不被删除。
- [ ] 无 API Key 仍能运行固定 Demo，且所有模型生成的证据和界面均显示模拟标记。

### 7.2 安全和工程

- [ ] 提交 `sample_repo` 以外的 repository 值、路径穿越或修改运行副本外的文件时请求被拒绝。
- [ ] 模型返回非 JSON、结构不合法、调用超时和受控命令超时均有自动化测试。
- [ ] 日志不包含 `OPENAI_API_KEY` 或完整环境变量；前端构建中不包含密钥。
- [ ] 命令来自每个示例仓库的后端白名单，不使用 `shell=True`，不接受模型返回的任意参数。
- [ ] 核心迁移、重试、超时、无效 Schema 和循环上限测试通过。
- [ ] README 中启动、测试、Demo 和评测命令均在当前工作区实际执行过，验收报告保留真实输出。

## 8. 轻量评测

评测模块使用固定任务集，每条任务包含需求、验收关键词/规则、可选预置缺陷标识和期望测试命令。报告只使用持久化记录计算：

| 指标 | MVP 定义 |
| --- | --- |
| 需求覆盖率 | Reviewer 输出的 `requirement_coverage` 平均；这是结构化审查判断，不是独立真值。
| 测试是否通过 | `test_result.status == passed`，其底层证据是受控命令的真实 exit code。
| Reviewer 缺陷检出 | 固定的 secret-exposure 任务中，Reviewer 是否返回 `changes_requested` 并在 `security_findings` 中检出预置关键证据。
| 工作流成功率 | `completed` 运行数 / 总运行数，同时按 provider mode 分组。
| 平均执行耗时 | 固定任务 run 的 `updated_at - created_at` 算术平均，附样本数；对外称“端到端历时”。
| 模型调用数 | 持久化 model_calls 条数；重试调用也计入。
| Token 使用量 | 求和 provider 返回的 usage；Demo Provider 为 0 且报告标记 `simulated=true`，不得解读为真实模型节省。

Demo、DeepSeek 和 OpenAI 运行必须按 provider mode 分开汇总，报告记录任务集版本、运行时间、provider/model 和样本数，不将单次结果外推为“准确率”或“提效比例”。

## 9. Demo 能力与真实边界

| 能力 | Demo Mode | DeepSeek / OpenAI Mode |
| --- | --- | --- |
| 编排、SQLite 持久化、事件时间线 | 真实 | 真实 |
| 人工批准与节点重试 | 真实 | 真实 |
| 测试子进程、exit code 和耗时 | 真实 | 真实 |
| Planner/Developer/Reviewer/Reporter 内容 | 确定性模拟，必须标记 | 真实 API 返回，仍需 Schema 校验 |
| Token 统计 | 记录 0 且必须结合 simulated 标记 | 仅使用 API usage |
| 原仓库写入/PR | 不支持 | 不支持 |

## 10. 合理假设

- RepoPilot 为本地单用户演示工具，后端通过单 Worker 顺序执行；租约过期 job 可恢复，但不承诺外部模型请求 exactly-once。
- Worker 默认与 API 同进程，也可作为单独 OS 进程运行；SQLite 是队列、checkpoint、审批、attempt 与 artifacts 的事实源。
- 超时通过应用层 deadline 和子进程 timeout 实现，不依赖外部任务队列。
- 默认只有项目自带的 `sample_repo`；服务端 RepositoryCatalog 可由管理员登记 trusted、pinned-commit worktree，并管理仓库级命令白名单与不可变容器 image。客户端不能提交 path/ref/command/image。
