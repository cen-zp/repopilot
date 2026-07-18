# RepoPilot 架构与协议（P1 + P2 受控仓库接入）

## 1. 架构目标与技术决策

RepoPilot 是一个本地单用户、单体架构的多 Agent 软件交付工作台。MVP 的目标不是追求任意图编排，而是把一条小而完整的链路做到可运行、可审查、可恢复：

`Planner → 计划批准 → Developer 生成候选 Diff → Diff 批准 → Apply → Test → Reviewer → Reporter`

### 为什么选择自建显式状态机，而不是 LangGraph

- 当前工作流是固定主链加一个有上限的 Developer 修正环，分支很少；明确的 `RunStatus` 和迁移函数足够表达。
- 状态、人工门禁、重试和持久化语义都在项目代码中可直接阅读和测试，更适合面试演示。
- 避免为当前用不到的 checkpoint adapter、动态 graph 和框架升级增加成本。
- Agent Schema 与 `ModelProvider` 已解耦；持久 job、checkpoint、attempt 和人工分支由 SQLite 显式实现，出现动态并行 DAG 后再评估 LangGraph。

## 2. 逻辑架构

```mermaid
flowchart TB
    UI["React + TypeScript 工作台"]
    API["FastAPI REST API"]
    WORKER["Single leased BackgroundWorker"]
    ORCH["WorkflowEngine 显式状态机"]
    PROVIDER["ModelProvider"]
    OPENAI["OpenAI Responses API"]
    DEEPSEEK["DeepSeek Chat Completions JSON mode"]
    DEMO["Deterministic Demo Provider"]
    EXEC["ControlledExecutor"]
    CATALOG["Administrator RepositoryCatalog"]
    WORKTREE["Pinned Git worktree"]
    CONTAINER["Digest-pinned Docker executor"]
    STORE["SQLite"]
    BASE["内置 sample_repo 基线"]
    COPY["data/runs/{run_id} 隔离副本"]

    UI -->|"REST + SSE / 轮询降级"| API
    API -->|"enqueue / approval CAS"| STORE
    API -->|"repository ID only"| CATALOG
    STORE -->|"claim + renewable lease"| WORKER
    WORKER --> ORCH
    ORCH --> STORE
    ORCH --> PROVIDER
    PROVIDER --> OPENAI
    PROVIDER --> DEEPSEEK
    PROVIDER --> DEMO
    ORCH --> EXEC
    CATALOG --> WORKTREE
    ORCH --> WORKTREE
    WORKTREE --> CONTAINER
    BASE -->|"生成候选 Diff 时复制；Diff 批准后应用"| COPY
    EXEC --> COPY
```

### 责任边界

- API 层：校验 HTTP 输入，原子记录审批并入队，不在请求线程调用模型或测试。
- `BackgroundWorker`：单线程领取 SQLite job，续租并回收过期 lease。
- `WorkflowEngine`：唯一有权更新 run status 的组件，串联 Agent、人工门禁、隔离副本、测试与产物。
- `ModelProvider`：为 Planner/Developer/Reviewer/Reporter 提供结构化结果，不改状态、不写代码、不运行 shell。
- Test Agent：不伪造测试结果；内置样例通过宿主 `ControlledExecutor`，管理员 worktree 强制通过 Docker executor，二者都校验完整 argv。
- SQLite：保存 run、job、lease、attempt、approval、checkpoint、Agent 投影、事件、产物、模型调用和评测报告。

## 3. 目录规划

```text
RepoPilot/
├─ backend/
│  ├─ repopilot/
│  │  ├─ api.py             # REST 接口
│  │  ├─ config.py          # .env 与上限
│  │  ├─ db.py              # SQLite schema/repository
│  │  ├─ evaluation.py      # 固定评测集
│  │  ├─ main.py            # FastAPI 入口
│  │  ├─ providers.py       # Demo/DeepSeek/OpenAI Provider
│  │  ├─ schemas.py         # 唯一协议真源
│  │  ├─ security.py        # 路径校验与受控执行
│  │  ├─ worker.py          # 单 Worker、租约 token 与过期回收
│  │  ├─ worker_process.py  # 独立 Worker 进程入口
│  │  ├─ runtime.py         # API/Worker 共享依赖装配
│  │  ├─ repositories.py    # 服务端仓库登记与策略目录
│  │  ├─ workspaces.py      # pinned worktree、锁、状态与清理
│  │  ├─ container_runner.py# fail-closed Docker pytest executor
│  │  ├─ prompt_files.py    # 模型输入文件过滤和总量限制
│  │  └─ workflow.py        # 状态机
│  └─ tests/
├─ frontend/
│  └─ src/                       # 新建任务、运行详情与证据组件
├─ sample_repo/                       # 应用自带的安全基线
├─ data/runs/                         # gitignore 的 sample_repo 运行副本
├─ data/worktrees/                    # gitignore 的受控 worktree、状态与锁
├─ docs/
├─ .env.example
└─ README.md
```

## 4. 状态模型

`backend/repopilot/schemas.py` 是实现协议的唯一真源。文档中的枚举和字段必须与其保持一致。

### 4.1 RunStatus

| 值 | 含义 | 允许的下一步 |
| --- | --- | --- |
| `created` | run 已持久化 | `planning` |
| `queued` | 持久 job 等待或正由 Worker 领取 | 对应执行状态 |
| `planning` | Planner 正在执行 | `awaiting_approval` / `failed` |
| `awaiting_approval` | 等待 plan/diff/reviewer_confirmation 三类显式 checkpoint | `developing` / `applying` / `reporting` / `rejected` |
| `rejected` | 人工拒绝 | 终态 |
| `developing` | Developer 正在生成完整文件内容 | `applying` / `failed` |
| `applying` | 已产生 diff，正写入 run 隔离副本 | `testing` / `failed` |
| `testing` | 受控命令正在执行 | `reviewing` / `failed` |
| `reviewing` | Reviewer 审查需求、diff 和真实测试证据 | `developing` / `awaiting_approval` / `reporting` / `failed` |
| `reporting` | Reporter 正在生成交付报告 | `completed` / `failed` |
| `completed` | 报告已保存 | 终态 |
| `failed` | 当前节点失败 | 可人工从建议节点重试 |

`AgentStatus` 为 `pending | running | waiting | succeeded | failed | skipped`。`agents` 保存 UI 当前投影；`workflow_attempts` 追加保存每次 job/Agent 执行的 node、trigger、provider/model、prompt/schema version、前后 checkpoint 与错误，旧尝试不覆盖。

### 4.2 状态图

```mermaid
stateDiagram-v2
    [*] --> created
    created --> queued
    queued --> planning
    planning --> awaiting_approval: plan_valid
    planning --> failed: planner_error
    awaiting_approval --> queued: approve_plan_or_diff
    queued --> developing: generate_diff_job
    awaiting_approval --> reporting: approve_reviewer_confirmation
    awaiting_approval --> rejected: reject
    developing --> awaiting_approval: candidate_diff_saved
    awaiting_approval --> applying: approve_bound_diff
    developing --> failed: developer_error
    applying --> testing: files_written_to_run_copy
    applying --> failed: path_or_write_error
    testing --> reviewing: test_evidence_saved
    testing --> failed: executor_timeout_or_error
    reviewing --> reporting: approved
    reviewing --> developing: changes_requested_and_iteration_available
    reviewing --> awaiting_approval: human_confirmation
    reviewing --> reporting: changes_requested_and_iteration_exhausted
    reviewing --> failed: reviewer_error
    reporting --> completed: report_saved
    reporting --> failed: reporter_error
    failed --> planning: retry_planner
    failed --> developing: retry_developer
    failed --> testing: retry_test
    failed --> reviewing: retry_reviewer
    failed --> reporting: retry_reporter
```

### 4.3 迁移表与产物

| 当前状态 | 触发/校验 | 下一状态 | 保存的证据 |
| --- | --- | --- | --- |
| `created` | enqueue `plan` job | `queued` | `run.created`, `job.queued`, Planner attempt |
| `planning` | `PlanOutput` 经 Pydantic 验证 | `awaiting_approval` | `plan`, `approval.required` |
| `awaiting_approval` | `approval_checkpoint=plan` 且 approve | `queued` | 绑定 plan artifact 的 approval + `generate_diff` job |
| `awaiting_approval` | current_node=`reviewer_confirmation` 且 approve | `reporting` | approval note/event |
| `awaiting_approval` | reject | `rejected` | rejection note/event |
| `developing` | `DeveloperOutput` 合法且生成非空 diff | `awaiting_approval` | `developer_output`、候选 `patch` 与 SHA-256；不写文件 |
| `awaiting_approval` | `approval_checkpoint=diff` 且 approve | `queued` | 绑定 patch artifact ID/hash + `apply_diff` job |
| `applying` | `safe_resolve` 校验后写 run workspace | `testing` | `developer_output`, `patch.applied` |
| `testing` | 受控命令结束且未超时 | `reviewing` | `test_result`（包真实 exit code/耗时/截断输出） |
| `testing` | 命令超时 | `failed` | Test error/event，`failed_node=test` |
| `reviewing` | verdict=`approved` | `reporting` | `review` |
| `reviewing` | verdict=`changes_requested` 且未达上限 | `developing` | review/event，从不变基线重建 workspace |
| `reviewing` | verdict=`changes_requested` 且已达上限 | `reporting` | review；Reporter 必须如实表达未通过结论 |
| `reviewing` | verdict=`human_confirmation` | `awaiting_approval` | review + `approval.required` |
| `reporting` | `ReporterOutput` 合法 | `completed` | `report`, `run.completed` |
| 任一执行态 | 超时、Schema 失败、路径违规或其他异常 | `failed` | 脱敏 error + `run.failed` + `failed_node` |

重要边界：测试 exit code 非 0 仍是一份有效的真实证据，应进入 Reviewer；“测试未通过”不等于“Test Agent 无法执行”。

## 5. Agent 结构化协议

### 5.1 协议规则

- `backend/repopilot/schemas.py` 的 Pydantic 模型是唯一真源；DeepSeek、OpenAI 和 Demo Provider 都必须返回同样的对象。
- Provider 返回 `ProviderResult`，编排器再用目标 Schema 执行一次 `model_validate`；不假定模型总能返回有效 JSON。
- Agent 只返回结果，不直接更新 run status。
- Demo Provider 使用相同 Schema，但 `simulated=true`、model=`repopilot-demo-rules-v1`；它的模型 Token 值为 0，UI 必须与真实 OpenAI 调用分开展示。

### 5.2 Planner

Provider 输入：`requirement: str`、`criteria: list[str]`、`repo_tree: list[str]`。

`PlanOutput`：

```json
{
  "summary": "string (1..4000)",
  "assumptions": ["string"],
  "risks": ["string"],
  "ambiguities": ["string"],
  "steps": [{
    "id": "string (1..80)",
    "title": "string (1..240)",
    "description": "string (1..2000)",
    "depends_on": ["step-id"],
    "agent": "planner|developer|test|reviewer|reporter"
  }]
}
```

`steps` 为 1..30 项。实现应在 Pydantic 长度校验之外检查 step ID 唯一、依赖引用存在且无环；如 MVP 未做后三项，应在验收报告中明示。

### 5.3 Developer

Provider 输入：`requirement: str`、已批准的 `PlanOutput`、run workspace `Path`。DeepSeek/OpenAI Provider 只读取 workspace 内有界文本文件。

`DeveloperOutput`：

```json
{
  "summary": "string (1..4000)",
  "changes": [{
    "path": "safe/relative/path",
    "content": "complete new file content, max 100000 chars",
    "reason": "string (1..1000)"
  }],
  "suggested_test_command": ["pytest", "-q"]
}
```

`changes` 为 1..20 项。`FileChange.path` 拒绝绝对路径、`..` 和 `~`。编排器先用旧/新完整文件内容生成 unified diff 并保存 `patch`，然后才进入 `applying` 写入隔离副本。原始 `sample_repo` 不会被修改。

### 5.4 Test

Test Agent 不有模型输出 Schema。`ControlledExecutor` 将 Developer 的 `suggested_test_command` 与服务端允许的命令进行完整 argv 匹配，不使用 `shell=True`。产物 `test_result` 形如：

```json
{
  "command": ["pytest", "-q"],
  "status": "passed|failed|timed_out",
  "exit_code": 0,
  "duration_ms": 812,
  "output": "bounded stdout + stderr",
  "timed_out": false
}
```

### 5.5 Reviewer

Provider 输入：`requirement`、`criteria`、unified diff、真实 `test_result`。

`ReviewerOutput`：

```json
{
  "verdict": "approved|changes_requested|human_confirmation",
  "summary": "string (1..4000)",
  "requirement_coverage": 0.0,
  "blocking_issues": ["string"],
  "security_findings": ["string"]
}
```

`requirement_coverage` 范围为 0..1，两类 finding 各不超过 30 条。Reviewer 对证据做判断，但不能修改真实测试记录。

### 5.6 Reporter

Provider 输入：`requirement`、diff、test result、已验证 `ReviewerOutput`。

`ReporterOutput`：

```json
{
  "title": "string (1..240)",
  "summary": "string (1..8000)",
  "changed_files": ["relative/path"],
  "test_summary": "string (max 4000)",
  "risks": ["string"],
  "final_conclusion": "string (1..4000)"
}
```

Reporter 只汇总已有证据。UI 中的耗时、模型调用数和 Token 来自 SQLite 统计，不来自 Reporter 文本。

### 5.7 ProviderResult

```json
{
  "data": "validated target model or raw provider payload",
  "input_tokens": 0,
  "output_tokens": 0,
  "simulated": false,
  "model": "model name"
}
```

DeepSeek Provider 使用 OpenAI-compatible Chat Completions JSON mode，再执行 `json.loads` 与 Pydantic `model_validate`；OpenAI Provider 使用 Responses API 的结构化 parse 能力，并由工作流再次校验。空内容、无效 JSON、超时或 Schema 错误都记录为失败调用，DeepSeek/OpenAI 密钥会在错误文本中替换为 `[REDACTED]`。

## 6. 失败、超时、重试和迭代

### 6.1 超时与上限

- 单模型 Agent 调用由 `AGENT_TIMEOUT_SECONDS` 限制，超时后运行进入 `failed`。
- 受控测试由 `TEST_TIMEOUT_SECONDS` 限制，超时后终止子进程并保存 timeout 证据。
- Developer 输出总长度由 `MAX_OUTPUT_CHARS` 限制，同时 Pydantic 限制 20 个文件、单文件 100,000 字符。
- Developer → Test → Reviewer 修正轮次由 `MAX_ITERATIONS` 限制。每轮都从不变的内置基线重建 workspace，防止失败轮次污染后续结果。
- stdout/stderr 合并后按 `MAX_OUTPUT_CHARS` 截断保存。

### 6.2 失败分类与重试语义

| 失败 | 处理 | 手动重试节点 |
| --- | --- | --- |
| 模型超时/无效 Schema | 脱敏记录 model call，Agent/run 进入 `failed` | 当前 Agent |
| Developer 输出超限、空 diff、路径越界 | 禁止写入，run 失败 | `developer` |
| 测试命令非白名单 | 受控执行器拒绝 | `test` 或 `developer` |
| 测试超时 | 保存 timeout 证据，run 失败 | `test` |
| 测试 exit code 非 0 | 保存真实证据并继续 Reviewer | 由 Reviewer 决定是否进入下一修正轮 |
| Reporter/Reviewer 失败 | 保留上游产物 | `reviewer` / `reporter` |

MVP 采用明确的人工重试，不隐式重复模型调用。`POST /api/runs/{id}/retry` 只接受 `planner|developer|test|reviewer|reporter`；未指定时使用 `failed_node`。

- Planner 重试会生成新计划并再次进入人工批准。
- Developer 重试会先从基线重建 run workspace，再重跑交付环。
- Test/Reviewer/Reporter 重试复用已保存的上游产物。
- 旧 event、artifact 和 model call 都不会被删除，Agent `attempt` 每次启动 +1。

## 7. 人工门禁

### 7.1 计划批准

Planner 成功后，run 必须停在 `awaiting_approval`、`current_node=plan_approval`、`approval_checkpoint=plan`。人工 approve 之前：

- 不创建 Developer 变更；
- 不将任何 Agent 生成内容写入 run workspace；
- 不执行测试命令。

Planner 在生成计划前读取隔离副本或固定 commit worktree，但不会写入 Agent 生成内容。计划批准后 Worker 重建或重置该 workspace，Developer 只生成候选 Diff；此时 workspace 仍与基线一致，也不会执行测试。

### 7.2 Diff 批准

候选 Diff 保存为不可变 patch artifact，并记录 ID 与 SHA-256。run 停在 `current_node=diff_approval`；批准请求必须显式携带 `checkpoint=diff`。后端在同一 SQLite 事务中校验 checkpoint/version、记录 approval、绑定当前 patch artifact 并入队 `apply_diff`。重复或过期批准返回 409。只有该 job 才能把获批内容写入 `data/runs/{run_id}` 的样例副本或 `data/worktrees/{run_id}` 的受控 worktree。

### 7.3 Reviewer 确认

Reviewer 返回 `human_confirmation` 时，复用 `awaiting_approval` 状态，但 `current_node=reviewer_confirmation`。approve 将继续 Reporter，reject 将终止运行。Reporter 必须保留 Reviewer 原始 verdict，不把人工接受改写成模型审查通过。

## 8. SQLite 数据模型

SQLite 启用 `foreign_keys=ON` 和 WAL，当前使用 `PRAGMA user_version=3` 做增量迁移。P1 在原表基础上新增 job、attempt、approval 等事实表，v3 进一步加入 lease token fencing：

### `workflow_jobs`

持久保存 `action`、`status`、`attempt_id`、幂等键、lease owner/expiry、heartbeat、恢复标记和错误。Worker 通过 `BEGIN IMMEDIATE` 原子 claim；有效 lease 不可被抢占，过期 lease 回到 queued。

### `workflow_attempts`

每次 job/Agent 执行一行，保存 node、attempt_no、trigger、前后 checkpoint、provider/model、prompt/schema version、状态和错误。

### `approvals`

保存 checkpoint、decision、note，以及被批准 artifact 的 ID 与 SHA-256。`agents` 仍只是 UI 当前状态投影。

### `runs`

除原字段外增加 `approval_checkpoint`、`checkpoint`、`version`、`approved_patch_artifact_id`、`active_attempt_id`。

`repository` 是严格格式的 Catalog ID，不是用户输入路径。默认 Catalog 只有 `sample_repo`；管理员文件才持有 trusted source path、pinned commit、container image 和测试 argv。`failed_node` 为默认重试位置。

### `agents`

`(run_id, name)` 联合主键，保存 `status`、`attempt`、`started_at`、`finished_at`、`error`。这是 UI 所用的当前 Agent 投影。

### `events`

`id`、`run_id`、`sequence`、`event_type`、`node`、`message`、`payload` (JSON)、`created_at`。`sequence` 是 run 内单调时间线，支持 UI 稳定排序。

### `artifacts`

增加 `attempt_id`、`node`、`revision`、`content_sha256`。主要 kind 为 `plan`、`patch`、`developer_output`、`test_result`、`review`、`report`。

### `model_calls`

除调用与 usage 外增加 `attempt_id`、`provider`、`prompt_version`、`schema_version`；不保存 API key。

### `evaluation_reports`

`id`、`report` (JSON)、`created_at`。报告保存每个固定任务的 run id 和聚合统计，能回溯原始运行证据。

### 一致性边界

审批、version CAS、approval event 与后续 job 入队在同一事务中完成；job claim 使用租约、唯一 lease token 和续租。单 Worker 可内嵌或独立运行；旧 token 不能提交已被回收的 job，但这仍不是分布式 exactly-once。外部 Provider 已完成但结果落库前崩溃时，仍可能产生重复请求或费用。

## 9. REST API 契约

### 请求/Response Schema

- `CreateRunRequest`: `requirement` 5..12,000 字符，`acceptance_criteria` 最多 30 项，`repository` 只能是严格 ID；额外 path/ref/command 字段被拒绝，ID 再由服务端 Catalog 解析。
- `ApprovalRequest`: 必填 `checkpoint=plan|diff|reviewer_confirmation`，可选 `note` 最长 2,000 字符。
- `RetryRequest`: 可选 `from_node`，只能为 `planner|developer|test|reviewer|reporter`。
- `RunDetail`: run summary + approval checkpoint + execution + attempts + approvals + agents + events + artifacts + stats。
- `StatsView`: `duration_ms`、`model_calls`、`input_tokens`、`output_tokens`、`simulated_calls`、`iterations`。

| 方法 | 路径 | 用途 | 返回/错误 |
| --- | --- | --- | --- |
| `GET` | `/api/health` | 健康检查与 provider mode | `HealthResponse` |
| `GET` | `/api/repositories` | 列出不含主机路径/镜像/命令的安全仓库能力 | `RepositoryView[]` |
| `POST` | `/api/runs` | 创建 run 并入队 Planner | 201 `RunDetail` |
| `GET` | `/api/runs` | 列出运行 | `RunSummary[]` |
| `GET` | `/api/runs/{run_id}` | 获取状态、Agent、时间线、产物和统计 | 200/404 |
| `GET` | `/api/runs/{run_id}/events/stream` | 按 sequence 重放并持续推送 timeline SSE | 200/404 |
| `POST` | `/api/runs/{run_id}/approve` | 批准显式 checkpoint；Diff 门绑定 artifact/hash | 200/404/409 |
| `POST` | `/api/runs/{run_id}/reject` | 拒绝当前人工门禁 | 200/404/409 |
| `POST` | `/api/runs/{run_id}/retry` | 失败后定点重试 | 200/404/409 |
| `POST` | `/api/evaluations` | 执行固定评测集 | 201 `EvaluationReport` |
| `GET` | `/api/evaluations` | 列出评测报告 | `EvaluationReport[]` |
| `GET` | `/api/evaluations/{id}` | 获取指定报告 | 200/404 |

SQLite events 是 SSE 唯一事实源。`after` 与 `Last-Event-ID` 使用较大非负游标，服务端发送固定 `event: timeline`、`id: sequence` 和完整事件 JSON；15 秒注释 heartbeat 不推进游标。只有观察到持久化终态事件后才关闭，避免 run 状态与终态事件分事务提交时漏发。前端收到事件后只防抖刷新完整 `RunDetail`，不直接拼接局部状态；连接失败时恢复轮询并退避重连。当前没有 WebSocket 或独立 artifact 下载接口。

## 10. 安全威胁与缓解

| 威胁 | 攻击面 | MVP 缓解 |
| --- | --- | --- |
| 路径穿越 | Developer file path、run id | `PurePosixPath` 预校验 + `safe_resolve` 后验证仍在 root；拒绝绝对路径、`..`、`~` |
| 任意本地路径/ref/命令 | 新建 run | 请求只含严格 repository ID；服务端管理员文件保存绝对 path、完整 commit、不可变 image 和受控 argv |
| Shell 注入 | `suggested_test_command` | `ControlledExecutor` 校验完整 argv 白名单，不使用 shell，限定 cwd/timeout/output |
| 未批准写入 | Developer/Apply | 计划门只授权生成 Diff；Diff 门绑定 artifact/hash 后才应用；永不回写基线 |
| Prompt injection/数据出境 | 需求或仓库内容 | 模型没有 shell/任意文件工具；统一排除 `.git`、`.env`、凭据、私钥、证书与缓存并限制文件总量；执行权限由代码层固定 |
| Git checkout 副作用 | `.gitattributes`、hooks、submodule、symlink | checkout 前检查 pinned tree；拒绝 attributes/submodule/symlink/超限树，禁 hooks/全局配置，以 common-dir lock 串行 |
| 不可信测试代码 | 管理员 Git worktree | 强制 digest/image-ID 容器，`--pull=never`、禁网、非 root、只读 rootfs、cap-drop、资源/输出/超时限制；无 Docker 时 fail closed |
| 丢租约旧 Worker | Provider/result/artifact/workspace/test | SQLite mutation 在同一 `BEGIN IMMEDIATE` 事务内校验 job owner+token+expiry+run；workspace、pytest 和模型等外部副作用保留前后协作式检查；不宣称已发请求 exactly-once |
| 密钥泄露 | 前端、日志、DB、sample repo | API key 只在后端 `.env`；提供 `.env.example`；错误中替换 key；前端不包含 key |
| 无限 Agent 循环 | Reviewer changes requested | `MAX_ITERATIONS` 硬上限 |
| 资源耗尽 | 超长 prompt/output/test | Pydantic 输入上限、文件/输出上限、Agent/Test timeout |
| 模型伪造测试 | Reviewer/Reporter 文本 | test result 由子进程记录；model call 由 Provider 记录；Demo call 有 `simulated` 标记 |
| 前端注入 | diff/log 中的 HTML | React 按纯文本渲染，不使用未清洗 HTML |

宿主 `ControlledExecutor` 只用于项目自带、可审查的 `sample_repo`，不等同于容器 sandbox。管理员 Git worktree 已接入独立 Docker 路径且没有宿主回退；固定基础镜像 digest 的 runner 已完成临时 pinned Git 仓库真实 smoke，验证容器 pytest、源仓库不变与完成清理。该证据仍是本地 Python/pytest profile 验收，不能外推为通用生产沙箱认证。

## 11. 日志、时间线与统计

- `events.sequence` 提供 run 内稳定顺序，事件包括 `run.created`、`state.changed`、`agent.started`、`model.call_completed`、`approval.required`、`patch.applied`、`run.failed`、`run.completed` 等。
- 事件 `payload` 保存结构化摘要，不保存 API key。模型错误经 `_sanitize` 脱敏后才入库。
- `StatsView.duration_ms` 当前是 `updated_at - created_at`，因此包含人工等待时间；对外应称“端到端历时”，不称“纯执行时间”。
- Token 来自 Provider usage。Demo Provider 记录 0 token，同时 `simulated_calls > 0`；评测和 UI 必须根据该字段避免将 Demo 0 token 解读为真实模型节省。

## 12. 轻量评测

`EvaluationReport` 按 provider mode 保存实际执行结果：

- `workflow_success_rate`: completed runs / task count。
- `test_pass_rate`: 真实 test result 通过的任务占比。
- `average_requirement_coverage`: Reviewer 结构化覆盖率的平均；它是 Reviewer 判断，不是独立真值。
- `reviewer_defect_detection_rate`: 固定预置缺陷案例中 Reviewer 是否产生对应阻塞证据。
- `average_duration_ms`: 样本 run 端到端历时平均。
- `total_model_calls/input_tokens/output_tokens`: 从 model_calls 聚合。

每份报告保存 `provider_mode`、`simulated`、`task_count`、每个 task 的 `run_id` 与 `limitations`。Demo、DeepSeek 和 OpenAI 结果不混合；不把小样本结果包装成准确率、提效比例或节省率。

## 13. 验证策略

### 核心后端测试

- 合法主链的全部状态和事件顺序。
- 计划批准前不存在 Developer 产物；Diff 批准前 workspace 与基线一致，拒绝后不测试。
- 重复审批只产生一个后续 job；有效 lease 不可抢占、过期 lease 可回收；attempt 历史不覆盖。
- 每个 Agent 无效 Schema、Provider timeout、Test timeout 与非白名单命令。
- 绝对路径、`../`、`~`、symlink 越界和输出上限。
- Reviewer 三种 verdict、修正轮数上限、人工确认和拒绝。
- 从 Planner/Developer/Test/Reviewer/Reporter 定点重试，旧事件与产物保留。
- Demo Provider 端到端运行，断言原始 `sample_repo` 内容不变、run copy 中产生 diff 且 pytest 真实通过。

### 前端与人工验收

- 新建任务、计划/Diff 双审批、Worker/attempt、阶段/Agent 状态、时间线、Diff、测试、Reviewer、Reporter 和统计均可见。
- 运行中优先 SSE，断线切换轮询并恢复连接；终态关闭 EventSource 与定时器，刷新后持久化证据仍存在。
- Demo 产物显示 `SIMULATED MODEL`，真实 pytest 证据单独标识。

## 14. 可重复 Demo

1. 不设 API Key 启动前后端，确认健康接口返回 `demo_simulated`。
2. 为 `sample_repo` 创建“增加 multiply 并补充 pytest”任务。
3. 批准 Planner 计划，等待候选 Diff；确认尚未应用或测试。
4. 核对 artifact/hash 后批准 Diff，观察 `applying → testing → reviewing → reporting → completed`。
5. 查看 unified diff、pytest 真实 exit code/耗时、Reviewer verdict、Reporter 报告和 model-call 统计。
6. 执行内置评测，保存报告；仅引用报告真实记录的样本数和指标。

Demo Provider 的 Planner/Developer/Reviewer/Reporter 内容是确定性模拟，SQLite 编排、人工门禁、隔离副本、diff 生成和 pytest 子进程是真实执行。如未实际使用 DeepSeek/OpenAI Provider 验收，对外只能说“已实现 Provider 适配”，不能声称已测量真实模型的交付质量。
