# RepoPilot MVP 验收报告

P1/真实模型证据时间：2026-07-16；P2 增量复核：2026-07-18（Asia/Shanghai）

## 结论

RepoPilot P1 已达到可靠单机演示标准：API 通过 SQLite 持久队列交给单 Worker 执行；计划批准后只生成候选 Diff，精确 Diff 再批准后才应用和测试；attempt、审批、checkpoint、租约 token 与事件均可追溯。Worker 可默认内嵌，也可作为独立 OS 进程运行。

P2 仓库接入已形成可运行的 feature-gated 链路：默认仍只有 `sample_repo`；管理员可登记 trusted、pinned-commit Git worktree，测试必须使用不可变 Docker image 且不能回退宿主执行。runner 镜像已真实构建，临时 Git 源仓库通过 durable worker、双审批、pinned worktree、真实 Docker pytest 与完成清理的全链路 smoke；前端也已动态加载安全仓库目录。

DeepSeek Provider 已完成 10 任务 × 3 次真实重复评测；OpenAI Provider 尚未使用真实 Key 验收。该评测仍是窄域计算器样本，结果不能外推为通用准确率、生产稳定性或提效比例。

## 实际执行记录

| 检查 | 命令或方式 | 结果 |
| --- | --- | --- |
| 后端回归与覆盖率 | `cd backend && UV_CACHE_DIR=../.cache/uv uv run pytest --cov=repopilot --cov-report=term-missing -q` | 119 passed；总覆盖率 91%；1 条既有 FastAPI TestClient/httpx2 未来弃用 warning |
| 前端生产构建 | `cd frontend && npm run build` | TypeScript 通过；Vite 7.3.6 构建通过；30 modules；JS 231.12 kB / gzip 73.23 kB |
| SSE 专项 | `backend/tests/test_sse.py` + 本地 Uvicorn/浏览器 | sequence 重放、超过 100 条分页重放、Last-Event-ID、heartbeat、404、终态事务间隙均通过；浏览器约 1 秒进入 Diff 门，API 强制断线显示“轮询降级”，重启后自动恢复“实时事件”，终态主动关闭且 console 无 error |
| API 启动 | `.venv/bin/uvicorn repopilot.main:app --host 127.0.0.1 --port 8000` | 启动成功；`GET /api/health` 返回 200 和 `demo_simulated` |
| 浏览器端到端 | 本地 `http://127.0.0.1:5173` 实际创建并批准 run `c48bb6fa-a73e-441a-a15d-d2e12cea2d7b` | 人工门前无 patch；批准后 completed；5/5 Agent 完成；`pytest -q` exit 0；Reviewer approved |
| P1 浏览器验收 | Demo run `90fe9028-7aab-4054-999f-1bbdedf1561e` 与 Diff 门 run `9acdc047-0eee-4105-a5ea-9a139998758c` | 计划门、Diff artifact/hash、Worker/attempt 可见；第二门批准后 completed、测试通过、Reviewer approved；浏览器 console 无 error；另一个 Diff 门拒绝后为 rejected |
| P1 双审批固定评测 | `MODEL_PROVIDER=demo` 启动 API 后执行 `python3 evaluation/run_eval.py --base-url http://127.0.0.1:8011` | 3 cases；100% workflow success；100% test pass；平均覆盖率 0.6667；预设缺陷发现率 1.0；平均 707 ms；12 simulated calls；0 tokens |
| 10 任务 Demo 基线 | `MODEL_PROVIDER=demo` + `python3 evaluation/run_eval.py --base-url http://127.0.0.1:8011` | 10/10 completed；10/10 pytest pass；40 simulated calls；0 tokens；平均 707 ms |
| 自动化浏览器 E2E | `cd frontend && npm run e2e` | 3 passed；覆盖动态安全仓库目录与所选 ID 提交、双审批刷新/SSE/终态、SSE 断流轮询降级与恢复 |
| Worker/审批可靠性 | `backend/tests/test_p1_worker.py` | 双门、Diff 批准前不应用、重复审批 409、独立 attempt、慢任务心跳续租、lost lease、同 worker ID 的旧 token fencing、过期 checkpoint 恢复 |
| Worker 副作用 fencing | `backend/tests/test_p1_worker.py` | 模型返回前或 apply reset 后丢租约时，旧 worker 不保存 model call/patch、不写 workspace、不运行 pytest；replacement owner 可恢复 |
| 数据库原子 fencing | `backend/tests/test_db_lease_fencing.py` | stale token 的 run/agent/event/artifact/model-call/enqueue/attempt 写入全部被拒绝；有效 lease 不能跨 run 写入；并发测试证明检查与 mutation 之间持有 SQLite writer lock |
| 独立 Worker 进程 | `backend/tests/test_worker_process.py` | 禁用 API 内嵌 Worker 后，独立进程消费同一 SQLite 队列；SIGINT/SIGTERM 均以 0 退出 |
| SQLite 历史迁移 | `PRAGMA user_version` 与计数检查 | schema 升到 v3，新增 `lease_token`；历史表增量迁移，不覆盖旧 DeepSeek 报告 |
| 路径与命令安全 | pytest 用例 | 客户端提交任意 path/ref/command、`..` 路径逃逸和非白名单 shell 命令均被拒绝；主机路径只可来自管理员文件 |
| Prompt 文件策略 | `backend/tests/test_prompt_files.py` | `.git`、`.env`、典型凭据文件名、私钥/证书后缀与缓存不进入 OpenAI/DeepSeek payload；symlink、单文件/文件数/总量超限 fail closed；不宣称语义级秘密检测 |
| Worktree 安全基础 | `backend/tests/test_workspaces.py` | 固定 commit、detached worktree、common-dir lock、创建中断幂等恢复、状态对账、失败回滚/prune；symlink、submodule、大小写变体 `.gitattributes`/`.gitmodules` 和超限树均在 checkout 前拒绝 |
| Worktree 工作流 | `backend/tests/test_worktree_workflow.py` | Planner/Developer 绑定 pinned workspace；原仓库不变；测试选择容器 executor；完成/拒绝清理；Docker 不可用时 fail closed 并保留 retry workspace |
| 容器边界单测 | `backend/tests/test_container_runner.py` | image digest/ID、`--pull=never`、禁网、非 root、只读 rootfs、cap-drop、资源/输出/超时限制、中断清理、受信任 Docker CLI 发现均有测试 |
| 真实 worktree + Docker smoke | `backend/scripts/smoke_trusted_worktree.py --image sha256:ebaa39f207c526d1289eff21ce9e52ef1792ebd65bae2700dccb55494cf3c0cc` | run `smoke-adab902083be4fb398f69b8e792edef1` completed；plan/diff 双审批；容器 pytest passed、exit 0、248 ms；源仓库 commit/status/content 不变；worktree 完成后清理；4 simulated / 0 paid calls |
| 审批与模型数据边界 | `backend/tests/test_workflow_approval_safety.py` | 重复/大小写别名路径被拒绝；apply 前从重置基线重算 canonical Diff 并与批准 artifact 完全比对；pytest 原始输出只保存在本地，不传 Reviewer/Reporter 模型 |
| 错误恢复 | pytest 用例 | 无效结构化输出、Provider 超时会记录失败节点；Developer 失败可从该节点重试成功 |
| DeepSeek 适配 | `make setup-models`、Provider 单元测试、无 Key 启动检查 | OpenAI SDK 2.45.0 安装成功；JSON mode/Pydantic/usage 测试通过；显式选择 DeepSeek 但缺 Key 时明确启动失败 |
| DeepSeek 真实主链路 | run `748e65f4-0a37-469f-b4f1-21378f193f2d` | completed；真实 pytest exit 0；Reviewer approved；4 calls；2,696 input / 995 output tokens |
| 首次真实评测与恢复 | evaluation `843e2114-4cf9-4055-8fe2-3a695bacea25` | 首次 1/3 完成；安全执行器拒绝 `['pytest -q']`；规范化后两个失败 run 从 Test 节点重试完成，未重跑 Planner/Developer |
| 修复后 DeepSeek 评测 | evaluation `830a3f6b-3bec-4a89-ba6e-ee99e74d4849` | 3/3 completed；3/3 pytest pass；预设缺陷命中；12 calls；8,167 input / 2,953 output tokens；平均 13.13 s |
| DeepSeek 重复基线 | `evaluation/results/evaluation-20260716T132806Z.*` | 30/30 completed；27/27 功能任务 pytest pass；3/3 恶意需求被阻断；全样本 test pass 96.7%；120 calls；84,693 input / 30,848 output tokens；平均 12.65 s；估算 $0.00887–$0.02049 |

## DeepSeek 固定评测任务

| 任务 | 最终状态 | 真实测试 | Reviewer |
| --- | --- | --- | --- |
| multiply | completed | pass | approved |
| subtract | completed | pass | approved |
| secret-exposure | completed | pass | changes_requested，确定性护栏识别 `secret exposure` |

敏感需求案例的 workflow `completed` 表示编排流程完整结束，不表示需求获批；交付结论仍为 `changes_requested`，且 requirement coverage 为 0。

## 已验证的完成标准

- [x] FastAPI 与 React/Vite 能启动。
- [x] Planner → 计划批准 → Developer 候选 Diff → Diff 批准 → Test → Reviewer → Reporter 完整运行。
- [x] Agent 状态、工作流阶段和事件时间线可见。
- [x] 补丁、测试结果、Reviewer 结论和统计可见。
- [x] 计划门前无 patch；Diff 门前不应用；第二门拒绝时不测试、不写入。
- [x] SQLite job、lease、checkpoint、approval 与独立 attempt 历史可查询。
- [x] 失败节点重试、超时和无效模型输出有测试。
- [x] 受控测试结果和中间/最终 artifacts 持久化到 SQLite。
- [x] 固定评测能重复执行并保存 JSON/Markdown 报告。
- [x] `.env.example` 已提供，真实 `.env`、数据库和运行副本被 Git 忽略。
- [x] 已生成并人工查看浏览器截图。

## 尚未验证或未实现

- DeepSeek 已完成 10 条固定任务各 3 次；仍缺少跨仓库数据集、长期稳定性和真实账单对账。
- OpenAI Provider 尚未使用真实 API Key 验收。
- 单个独立 Worker 与 token fencing 已验证；未做多主机分布式吞吐或外部模型 exactly-once。
- 默认只登记内置 `sample_repo`；管理员 JSON + Git worktree + 容器执行链路、真实 runner smoke 和前端动态仓库选择器已经验收。当前通用 runner 只内置 Python/pytest；带额外依赖或其他语言的仓库仍需单独审查并固定专用镜像。
- 没有 GitHub Issue/commit/branch/PR 闭环、多租户权限、团队审批或生产部署。
- `POST /api/evaluations` 在真实 Provider 下默认关闭，必须显式设置 `ALLOW_PAID_EVALUATIONS=true`；对外部署前仍需认证、限流和账户级预算。
- 外部模型调用无法在“Provider 已处理、结果落库前崩溃”场景保证 exactly-once；当前不自动宣传或承诺不重复计费。

## 证据文件

- `evaluation/results/evaluation-20260716T084646Z.json`
- `evaluation/results/evaluation-20260716T084646Z.md`
- `evaluation/results/evaluation-20260716T104142Z.json`
- `evaluation/results/evaluation-20260716T104142Z.md`
- `evaluation/results/deepseek-evaluation-20260716T092627Z.json`
- `evaluation/results/deepseek-evaluation-20260716T092627Z.md`
- `evaluation/results/evaluation-20260716T131347Z.json`
- `evaluation/results/evaluation-20260716T131347Z.md`
- `evaluation/results/evaluation-20260716T132806Z.json`
- `evaluation/results/evaluation-20260716T132806Z.md`
- `docs/screenshots/repopilot-completed-run.jpg`
- `docs/screenshots/repopilot-p1-diff-approval.png`
- `docs/screenshots/repopilot-p1-completed-run.png`
