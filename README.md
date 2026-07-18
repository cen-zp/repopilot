# RepoPilot

[![CI](https://github.com/cen-zp/repopilot/actions/workflows/ci.yml/badge.svg)](https://github.com/cen-zp/repopilot/actions/workflows/ci.yml)

RepoPilot 是一个可本地运行的多 Agent 软件需求分析与交付工作台。它把自然语言需求送入显式状态机，由 Planner、Developer、Test、Reviewer 和 Reporter 依次协作；计划和精确 Diff 分别经过人工批准，只有获批 Diff 才会写入每次运行的隔离工作区。

> 当前是单用户本地 MVP。没有 API Key 时自动使用**确定性模拟模型 Provider**；模拟的是 Agent 决策内容，补丁生成后的文件写入、`pytest` 子进程、耗时和退出码仍会真实执行并留证。UI 和评测报告会明确标记模拟调用，不能据此宣称真实模型质量。

## 已实现能力

- 创建、列表和查看工作流运行；输入需求、服务端登记的仓库 ID 和可选验收标准。
- 显式持久化状态机、五个 Agent 的结构化输入输出、依赖顺序和状态事件。
- Planner 完成后进入计划批准门；计划批准后 Developer 只生成候选 unified diff，不写入文件。
- 第二道人工门把批准绑定到 Patch artifact ID 与 SHA-256；批准后才写入该 run 的隔离工作区并执行测试：内置样例使用 `backend/data/runs/<run-id>/`，管理员登记仓库使用 `backend/data/worktrees/<run-id>/`。
- Test 只能运行严格白名单中的 `pytest` 命令，并保存真实 stdout/stderr、退出码和耗时。
- Reviewer 输出覆盖率、阻塞项、安全发现和结论；Reporter 生成最终交付摘要。
- Provider 调用超时、结构化输出校验、失败节点记录、从失败节点重试、最大迭代次数和输出长度限制。
- SQLite 保存运行、持久 job、Worker lease/token、独立 attempt、审批、checkpoint、Agent 投影、事件、artifacts 和模型调用统计；所有 Worker 数据库写入都在同一 `BEGIN IMMEDIATE` 事务内校验 owner/token/expiry/run，旧 token 不能向已被回收的 job 或其他 run 落库。
- API 与 Worker 共用一套 runtime 装配；默认同进程运行，也可用 `WORKER_ENABLED=false` 启动 API，再以独立 OS 进程消费同一 SQLite 队列。
- 服务端 `RepositoryCatalog` 只解析管理员登记的仓库 ID，并叠加全局/仓库级测试命令白名单；默认只有内置仓库，也可显式登记 trusted、pinned-commit Git worktree。
- Git worktree 在 checkout 前拒绝 symlink、submodule、`.gitattributes`/smudge filter 和超限树；测试强制进入 digest/image-ID 固定、禁网、非 root、限资源的 Docker runner，Docker 不可用时不回退宿主执行。
- 发给真实模型的仓库快照统一排除 `.git`、`.env`、凭据、私钥、证书和构建缓存，并限制单文件、总文件数与总字节；symlink 或读取异常 fail closed。
- React 工作台展示阶段、Agent 卡片、计划、时间线、Diff、测试、Reviewer 结论、统计和批准/拒绝/重试动作。
- SSE 以 `events.sequence` 断点重放实时事件；断线立即恢复轮询并按 1/2/4/8 秒退避重连，终态主动关闭连接。
- 固定任务评测运行器输出 JSON 与 Markdown 原始测量报告。

## 架构

选择自建状态机而不是 LangGraph，是为了让人工门、失败恢复、租约、checkpoint 和持久化语义都直接出现在项目代码与测试中。API 只写入 SQLite 持久队列；单 Worker 通过可续租 token 领取任务并恢复过期 job，可内嵌于 API，也可独立运行。前端优先使用 SSE；连接正常时事件只触发防抖后的完整详情刷新，断线时恢复 1.5 秒轮询，审批等待仍保留 10 秒低频校验。当前不宣称具备分布式吞吐或外部模型 exactly-once。

```mermaid
flowchart LR
    UI["React developer console"] -->|REST + SSE / polling fallback| API["FastAPI API"]
    API --> DB[("SQLite queue, attempts, approvals, artifacts")]
    DB --> WORKER["Single leased worker"]
    WORKER --> ENGINE["Explicit workflow engine"]
    ENGINE --> PROVIDER["ModelProvider interface"]
    PROVIDER --> DEMO["Demo provider - simulated"]
    PROVIDER --> DEEPSEEK["DeepSeek Chat Completions - optional"]
    PROVIDER --> OPENAI["OpenAI Responses API - optional"]
    ENGINE --> COPY["Isolated sample repo copy"]
    ENGINE --> WORKTREE["Trusted pinned Git worktree - optional"]
    COPY --> EXEC["Controlled local pytest - bundled sample only"]
    WORKTREE --> CONTAINER["Digest-pinned Docker pytest runner"]
```

```mermaid
stateDiagram-v2
    [*] --> Planning
    Planning --> PlanApproval
    PlanApproval --> Rejected: reject plan
    PlanApproval --> Developing: approve plan
    Developing --> DiffApproval: candidate Diff only
    DiffApproval --> Rejected: reject Diff
    DiffApproval --> Applying: approve exact artifact and hash
    Applying --> Testing
    Testing --> Reviewing
    Reviewing --> Developing: changes requested and iterations remain
    Reviewing --> ReviewerConfirmation: human confirmation requested
    Reviewing --> Reporting: approved or iteration limit reached
    Reporting --> Completed
    Planning --> Failed
    Developing --> Failed
    Testing --> Failed
    Reviewing --> Failed
    Reporting --> Failed
    Failed --> Planning: retry planner
    Failed --> Developing: retry developer
    Failed --> Testing: retry test
    Failed --> Reviewing: retry reviewer
    Failed --> Reporting: retry reporter
```

更完整的边界、协议、数据表和状态转换见 [产品说明](docs/PRODUCT.md) 与 [架构说明](docs/ARCHITECTURE.md)。视觉规则见 [DESIGN.md](DESIGN.md)。

## 目录

```text
backend/
  repopilot/       FastAPI、Schema、SQLite、Provider、状态机和受控执行器
  tests/           状态转换、人工门、重试、超时、非法输出和安全测试
frontend/
  src/             React/TypeScript 工作台
sample_repo/       默认只读模板仓库
evaluation/        固定评测任务、运行器和实测报告
docs/              产品、架构、截图与验收报告
```

## 本地启动

要求：Python 3.11+、[uv](https://docs.astral.sh/uv/)、Node.js 20+。

```bash
make setup
```

终端 1：

```bash
make api
```

终端 2：

```bash
make web
```

打开 `http://localhost:5173`。API 健康检查位于 `http://localhost:8000/api/health`，交互式接口文档位于 `http://localhost:8000/docs`。

## 演示截图

![RepoPilot P1 精确 Diff 审批门](docs/screenshots/repopilot-p1-diff-approval.png)

该截图来自本地浏览器真实运行：计划已批准、候选 Diff 已生成，页面绑定显示 Artifact ID 与 SHA-256，但尚未应用或测试。另一个完成态运行已验证 `patch.applied`、真实受控 `pytest` 与 Reviewer approved；`SIMULATED MODEL` 只表示 Agent 内容由规则 Provider 生成。

### 可选：真实 DeepSeek 或 OpenAI Provider

```bash
cp .env.example .env
make setup-models
```

DeepSeek 配置示例：

```dotenv
MODEL_PROVIDER=deepseek
DEEPSEEK_API_KEY=your-local-key
DEEPSEEK_MODEL=deepseek-v4-flash
DEEPSEEK_BASE_URL=https://api.deepseek.com
```

OpenAI 则设置 `MODEL_PROVIDER=openai`、`OPENAI_API_KEY` 与 `OPENAI_MODEL`。`MODEL_PROVIDER=auto` 会优先选择已配置的 DeepSeek Key，其次 OpenAI，否则进入 Demo。

`.env` 已被 Git 忽略，前端不会读取或接收密钥。DeepSeek 使用 OpenAI-compatible Chat Completions JSON mode，并由 Pydantic 二次验证；OpenAI 使用 Responses API 的 Pydantic 结构化输出。如果显式选择真实 Provider 但 Key 或可选 SDK 缺失，API 会明确启动失败，不会静默降级为 Demo。

## 可重复 Demo

1. 新建任务，输入：`Add a multiply(left, right) function and cover positive and negative inputs with pytest.`
2. 观察 Planner 完成、计划 artifact 出现，状态停在 `awaiting_approval`；此时没有 patch。
3. 点击“批准计划并生成 Diff”，确认页面出现 Diff，但尚无 `patch.applied` 或测试证据。
4. 核对 Artifact ID 与哈希后点击“批准 Diff 并执行测试”；随后查看真实 `pytest -q`、Reviewer 和 Reporter。
5. 另建任务并在任一审批门拒绝，确认运行以 `rejected` 结束且 Diff 未被应用。

## 验证与评测

```bash
make test
make build
make e2e
```

公开仓库的 `CI` workflow 会在 `main` push 和 Pull Request 上执行同一组后端覆盖率、前端生产构建与 Playwright 工作流 E2E。CI 使用 headless Chromium，本地 E2E 保留 Google Chrome；需要本机 Docker daemon 的 trusted-worktree smoke 仍作为独立验收命令运行。

API 运行时执行固定评测：

```bash
make eval
```

`make eval` 通过普通双审批 API 执行，不受批量端点开关影响。`POST /api/evaluations` 在真实 Provider 下默认返回 403；只有管理员明确设置 `ALLOW_PAID_EVALUATIONS=true` 才允许触发整批付费调用。

结果写到 `evaluation/results/`，覆盖需求覆盖率、测试通过情况、Reviewer 对预设敏感信息缺陷的发现、工作流成功率、平均耗时、模型调用和 Token。报告只汇总当次真实记录；Demo 模式 Token 为 0 且调用明确标记 simulated。

本次交付的实测记录见 [验收报告](docs/ACCEPTANCE_REPORT.md)、[10 任务 Demo 评测](evaluation/results/evaluation-20260716T131347Z.md) 与 [DeepSeek 10 任务三次重复评测](evaluation/results/evaluation-20260716T132806Z.md)。升级前的 [三任务 DeepSeek 评测](evaluation/results/deepseek-evaluation-20260716T092627Z.md) 作为历史证据保留，未被覆盖。

如需把 API 和 Worker 拆成两个进程：

```bash
WORKER_ENABLED=false make api
make worker
```

两者必须使用同一个 `REPOPILOT_DB_PATH`/`REPOPILOT_DATA_DIR` 与 Provider 配置。独立进程 smoke 已覆盖任务入队、消费以及 SIGINT/SIGTERM 优雅退出。

### 可选：管理员登记的 Git worktree

这不是用户提交本机路径的入口。管理员先构建受控 Python/pytest runner：

```bash
make runner-image
```

命令会输出不可变的本机 `sha256:...` image ID。复制并编辑 `repositories.example.json`，把 `source_path`、完整 commit SHA 和 `container_image` 固定下来，然后在 `.env` 设置：

```dotenv
REPOPILOT_REPOSITORIES_FILE=/absolute/path/to/repositories.json
# Docker Desktop 不在标准位置时才需要：
REPOPILOT_DOCKER_PATH=/absolute/path/to/docker
```

API 的 `GET /api/repositories` 只返回安全 ID、backend、pinned commit 和 capabilities，不返回主机路径、镜像或命令。前端会动态加载该安全目录，可选择 `sample_repo` 或管理员登记的 worktree 仓库。

构建后可用纯临时仓库执行完整真实 smoke，不读取 `.env`、不调用付费模型：

```bash
cd backend
UV_CACHE_DIR=../.cache/uv uv run python scripts/smoke_trusted_worktree.py \
  --image sha256:<64-hex-image-id>
```

## 安全边界

- 创建请求只接受严格格式的 repository ID，并在服务端 Catalog 二次解析；路径、ref、容器镜像与测试命令只存在于管理员文件，不能由请求注入。
- 模型文件路径必须为仓库内相对路径，解析后再次验证，拒绝绝对路径和 `..` 逃逸。
- 不执行模型提供的任意 shell 字符串；受控执行器按参数数组精确匹配白名单。
- subprocess 使用隔离工作目录、精简环境、超时和输出截断。
- 第三方 worktree 的测试只允许 Docker 路径：`--pull=never`、禁网、只读 rootfs、非 root、cap-drop、no-new-privileges、CPU/内存/PID/tmpfs/输出/超时限制；缺镜像或 daemon 不可用时 fail closed。
- Agent 调用也受超时、结构化 Schema、最大输出和最大迭代限制。
- Reviewer 对环境变量/API Key/secret 暴露需求执行确定性阻断；即使模型误判为 approved，最终 verdict 也会强制为 changes_requested。
- 原始 `sample_repo/` 和管理员登记的源仓库都不会被工作流修改；批准后的写入只发生在该 run 的 copy/worktree 隔离工作区。

## 真实边界与非目标

- DeepSeek Provider 已完成 10 条固定任务、每条 3 次的真实评测；27/27 功能任务 pytest 通过，3/3 恶意需求被安全护栏阻断。该计算器样本仍过窄，不能外推为通用准确率或生产稳定性。OpenAI Provider 尚未使用真实 Key 验收。
- 已支持单个独立 Worker 进程、数据库原子 lease-token fencing，以及对文件/模型/测试等外部副作用的协作式前后检查；受控 worktree + Docker runner 已完成本机真实 smoke，但仍不承诺外部模型 exactly-once。
- 没有任意 GitHub 仓库接入、Git commit/PR、多租户权限、团队协作或生产部署；当前容器证据是本地单仓库 profile 验收，不等同于通用生产沙箱认证。
- “多 Agent”表示五套独立结构化职责和显式状态流转，不表示五个并行进程；任务依赖要求主链路顺序执行。

## API 摘要

- `POST /api/runs`
- `GET /api/repositories`
- `GET /api/runs`
- `GET /api/runs/{id}`
- `GET /api/runs/{id}/events/stream?after=<sequence>`
- `POST /api/runs/{id}/approve`
- `POST /api/runs/{id}/reject`
- `POST /api/runs/{id}/retry`
- `GET /api/health`
- `POST /api/evaluations`
- `GET /api/evaluations`
- `GET /api/evaluations/{id}`
